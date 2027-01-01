import csv
import logging
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from http import HTTPStatus
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone
from freezegun import freeze_time

from helpdesk.email import create_object_from_email_message
from helpdesk.forms import TicketForm
from helpdesk.models import FollowUp, Queue, SavedSearch, Ticket
from helpdesk.query import query_to_base64
from helpdesk.views.staff import calc_basic_ticket_stats

from .helpers import get_staff_user


class RunReportViewTests(TestCase):
    """
    Test suite for the run report view which can render different types of reports.
    """

    @classmethod
    def setUpTestData(cls):
        cls.template = "helpdesk/report_output.html"
        cls.user = get_staff_user()
        cls.url = reverse("helpdesk:run_report", args=["userpriority"])
        cls.queue = Queue.objects.create(title="Accounts", slug="accounts")
        cls.open_ticket = Ticket.objects.create(
            title="Account locked",
            status=Ticket.OPEN_STATUS,
            queue=cls.queue,
        )

    def test_url_resolves_correct_view(self):
        match = resolve(self.url)
        self.assertEqual(match.url_name, "run_report")

    def test_anonymous_user_cannot_access(self):
        # Act
        r = self.client.get(self.url)

        # Assert
        self.assertEqual(r.status_code, HTTPStatus.FOUND)
        self.assertRedirects(r, reverse("helpdesk:login") + f"?next={self.url}")

    def test_report_generation_works(self):
        # Act: Alice our support staff logs in
        self.client.force_login(self.user)

        r = self.client.get(self.url)

        # Assert
        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertTemplateUsed(r, self.template)
        self.assertContains(r, "Reports")
        self.assertNotContains(r, "Hi I shouldn't be on this page")

    def _set_created(self, ticket, year, month):
        Ticket.objects.filter(pk=ticket.pk).update(
            created=datetime(year, month, 15, tzinfo=UTC)
        )

    def test_monthly_report_lists_each_month_once(self):
        """Periods run from the first ticket's month to the last one's, inclusive."""
        self._set_created(self.open_ticket, 2025, 11)
        later = Ticket.objects.create(title="Later", queue=self.queue)
        self._set_created(later, 2026, 1)
        self.client.force_login(self.user)

        r = self.client.get(reverse("helpdesk:run_report", args=["usermonth"]))

        self.assertEqual(r.context["headings"][1:], ["2025-11", "2025-12", "2026-1"])

    def test_monthly_report_with_a_single_month(self):
        self._set_created(self.open_ticket, 2026, 3)
        self.client.force_login(self.user)

        r = self.client.get(reverse("helpdesk:run_report", args=["queuemonth"]))

        self.assertEqual(r.context["headings"][1:], ["2026-3"])

    def test_remaining_report_types_render_correct_headings(self):
        self.client.force_login(self.user)

        cases = (
            ("userstatus", "User by Status", "bar"),
            ("queuepriority", "Queue by Priority", "bar"),
            ("queuestatus", "Queue by Status", "bar"),
            (
                "daysuntilticketclosedbymonth",
                "Days until ticket closed by Month",
                "line",
            ),
        )

        for report, expected_title, expected_charttype in cases:
            with self.subTest(report=report):
                response = self.client.get(
                    reverse("helpdesk:run_report", args=[report])
                )
                self.assertEqual(response.status_code, HTTPStatus.OK)
                self.assertTemplateUsed(response, self.template)
                self.assertEqual(response.context["title"], expected_title)
                self.assertEqual(response.context["charttype"], expected_charttype)

    def test_days_until_closed_report_calculates_average(self):
        created = datetime(2026, 3, 10, tzinfo=UTC)
        tickets = [
            self.open_ticket,
            Ticket.objects.create(title="Second closed ticket", queue=self.queue),
        ]

        for ticket, days in zip(tickets, (2, 4), strict=True):
            Ticket.objects.filter(pk=ticket.pk).update(
                status=Ticket.CLOSED_STATUS,
                created=created,
                modified=created + timedelta(days=days),
            )

        self.client.force_login(self.user)
        response = self.client.get(
            reverse("helpdesk:run_report", args=["daysuntilticketclosedbymonth"])
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.context["headings"][1:], ["2026-3"])
        self.assertEqual(response.context["data"], [["Accounts", 3.0]])
        self.assertEqual(response.context["total_data"], ["Average", "3.0"])


class RunReportSavedQueryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.accounts = Queue.objects.create(title="Accounts", slug="accounts")
        cls.support = Queue.objects.create(title="Support", slug="support")
        for queue in (cls.accounts, cls.support):
            Ticket.objects.create(title=f"{queue.title} ticket", queue=queue)

    def setUp(self):
        self.client.force_login(self.user)

    def _run(self, report="queuestatus", **query):
        params = {"filtering": {}, "filtering_null": {}, "sorting": "created", **query}
        saved = SavedSearch.objects.create(
            user=self.user, title="Mine", query=query_to_base64(params)
        )
        url = reverse("helpdesk:run_report", args=[report])
        return self.client.get(url, {"saved_query": saved.pk})

    def _rows(self, response):
        return [row[0] for row in response.context["data"]]

    def test_saved_query_filters_the_report(self):
        r = self._run(filtering={"queue__id__in": [self.accounts.pk]})

        self.assertEqual(self._rows(r), ["Accounts"])
        self.assertEqual(r.context["total_data"][1], "1")

    def test_saved_query_search_string_filters_the_report(self):
        r = self._run(search_string="Support ticket")

        self.assertEqual(self._rows(r), ["Support"])

    def test_saved_query_sorted_by_last_followup(self):
        r = self._run(
            filtering={"queue__id__in": [self.accounts.pk]}, sorting="last_followup"
        )

        self.assertEqual(self._rows(r), ["Accounts"])

    def test_months_only_cover_the_filtered_tickets(self):
        Ticket.objects.filter(queue=self.support).update(
            created=datetime(2020, 1, 15, tzinfo=UTC)
        )
        Ticket.objects.filter(queue=self.accounts).update(
            created=datetime(2026, 3, 15, tzinfo=UTC)
        )

        r = self._run("queuemonth", filtering={"queue__id__in": [self.accounts.pk]})

        self.assertEqual(r.context["headings"][1:], ["2026-3"])

    def test_saved_query_matching_no_tickets(self):
        for report in ("queuestatus", "queuemonth", "daysuntilticketclosedbymonth"):
            with self.subTest(report=report):
                r = self._run(report, filtering={"status__in": [Ticket.CLOSED_STATUS]})

                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(self._rows(r), [])

    def test_unsupported_saved_query_is_reported(self):
        for filtering in ({"ships__id__in": [1]}, {"created__gte": "not a date"}):
            with self.subTest(filtering=filtering):
                r = self._run(filtering=filtering)

                self.assertRedirects(
                    r, reverse("helpdesk:report_index"), fetch_redirect_response=False
                )
                self.assertContains(
                    self.client.get(r.url), "cannot be used to filter reports"
                )

    def test_malformed_saved_query_is_reported(self):
        for params in (
            {"filtering": {"status__in": ["x"]}},
            {"filtering": {"status__in": [10**30]}},
            {"filtering": {"queue__id__in": 3}},
            {"filtering": {"created__gte": 5}},
            {"filtering": None},
            {"filtering_null": {"assigned_to__id__isnull": "x"}},
            {"search_string": 5},
            {"sorting": ["created"]},
        ):
            with self.subTest(params=params):
                r = self._run(**params)

                self.assertRedirects(
                    r, reverse("helpdesk:report_index"), fetch_redirect_response=False
                )
                self.assertContains(
                    self.client.get(r.url), "cannot be used to filter reports"
                )

    def test_undecodable_saved_query_redirects(self):
        for query in ("x", "/w==", query_to_base64([1]), query_to_base64(None)):
            for name, args in (("run_report", ["queuestatus"]), ("list", [])):
                with self.subTest(query=query, view=name):
                    saved = SavedSearch.objects.create(
                        user=self.user, title="Broken", query=query
                    )
                    r = self.client.get(
                        reverse(f"helpdesk:{name}", args=args),
                        {"saved_query": saved.pk},
                    )

                    self.assertEqual(r.status_code, HTTPStatus.FOUND)

    def test_report_without_a_saved_query_is_unfiltered(self):
        r = self.client.get(reverse("helpdesk:run_report", args=["queuestatus"]))

        self.assertEqual(self._rows(r), ["Accounts", "Support"])


class DaysUntilClosedReportTests(TestCase):
    CREATED = datetime(2026, 3, 10, tzinfo=UTC)

    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.accounts = Queue.objects.create(title="Accounts", slug="accounts")
        cls.support = Queue.objects.create(title="Support", slug="support")

    def _ticket(
        self, queue, closed_after=(), modified_after=0, status=Ticket.CLOSED_STATUS
    ):
        ticket = Ticket.objects.create(title="Ticket", queue=queue)
        for days in closed_after:
            FollowUp.objects.create(
                ticket=ticket,
                date=self.CREATED + timedelta(days=days),
                new_status=Ticket.CLOSED_STATUS,
            )
        Ticket.objects.filter(pk=ticket.pk).update(
            status=status,
            created=self.CREATED,
            modified=self.CREATED + timedelta(days=modified_after),
        )
        return ticket

    def _report(self):
        self.client.force_login(self.user)
        return self.client.get(
            reverse("helpdesk:run_report", args=["daysuntilticketclosedbymonth"])
        ).context

    def _merge(self, main, other, *, use_other_status=False):
        self.client.force_login(self.user)
        Ticket.objects.filter(pk=other.pk).update(
            submitter_email=f"ticket-{other.pk}@example.com"
        )
        url = reverse("helpdesk:merge_tickets")
        response = self.client.post(
            f"{url}?tickets={main.pk}&tickets={other.pk}",
            {
                "chosen_ticket": main.pk,
                "get_status_display": other.pk if use_other_status else main.pk,
            },
        )
        self.assertRedirects(
            response, main.get_absolute_url(), fetch_redirect_response=False
        )

    def test_merge_keeps_the_main_ticket_closing_date_in_reports(self):
        main = self._ticket(self.accounts, closed_after=[10])
        other = self._ticket(self.accounts, closed_after=[90])
        self._merge(main, other)

        self.assertEqual(main.followup_set.count(), 2)
        self.assertEqual(self._report()["data"], [["Accounts", 10.0]])
        stats = calc_basic_ticket_stats(Ticket.objects.all())
        self.assertEqual(stats["average_nbr_days_until_ticket_closed"], 10)
        monthly = self.client.get(
            reverse("helpdesk:run_report", args=["openedclosedbymonth"])
        ).context
        self.assertEqual(monthly["headings"][1:], ["2026-3"])
        self.assertEqual(monthly["data"][1], ["Closed", 1])

    @freeze_time("2026-06-18")
    def test_merge_closes_a_reopened_ticket_on_the_merge_date(self):
        main = self._ticket(
            self.accounts, closed_after=[10], status=Ticket.REOPENED_STATUS
        )
        other = self._ticket(self.accounts, closed_after=[90])
        self._merge(main, other, use_other_status=True)

        self.assertEqual(self._report()["data"], [["Accounts", 100.0]])
        closing = main.followup_set.get(date=timezone.now())
        self.assertEqual(closing.new_status, Ticket.CLOSED_STATUS)
        self.assertIsNone(closing.original_ticket_id)
        self.assertEqual(closing.user, self.user)
        self.assertFalse(closing.public)
        self.assertEqual(closing.email_recipients, [])

    def test_later_activity_does_not_change_a_merge_closing_date(self):
        main = self._ticket(self.accounts, status=Ticket.OPEN_STATUS)
        other = self._ticket(self.accounts, closed_after=[90])
        with freeze_time("2026-06-18"):
            self._merge(main, other, use_other_status=True)

        with freeze_time("2026-06-28"):
            main.refresh_from_db()
            main.followup_set.create(comment="A later note")
            self.assertEqual(self._report()["data"], [["Accounts", 100.0]])

    def test_merge_records_a_change_to_a_non_closed_status(self):
        main = self._ticket(self.accounts, closed_after=[10])
        other = self._ticket(self.accounts, status=Ticket.OPEN_STATUS)
        self._merge(main, other, use_other_status=True)

        change = main.followup_set.get(new_status=Ticket.OPEN_STATUS)
        self.assertFalse(change.public)
        self.assertIsNone(change.original_ticket_id)

    @freeze_time("2026-03-30")
    def test_closing_again_after_a_merge_counts_the_new_closing(self):
        main = self._ticket(self.accounts, closed_after=[10])
        other = self._ticket(self.accounts, closed_after=[5])
        self._merge(main, other)
        self.assertEqual(self._report()["data"], [["Accounts", 10.0]])

        for status in (Ticket.REOPENED_STATUS, Ticket.CLOSED_STATUS):
            response = self.client.post(
                reverse("helpdesk:kanban_update", args=[main.pk]),
                {"status": status},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(self._report()["data"], [["Accounts", 20.0]])

    def test_repeated_merges_keep_the_original_ticket_on_followups(self):
        first = self._ticket(self.accounts, closed_after=[90])
        second = self._ticket(self.accounts, closed_after=[30])
        main = self._ticket(self.accounts, closed_after=[10])
        first_closing = first.followup_set.get()
        second_closing = second.followup_set.get()
        self._merge(second, first)
        self._merge(main, second)

        self.assertEqual(
            main.followup_set.get(pk=first_closing.pk).original_ticket_id, first.pk
        )
        self.assertEqual(
            main.followup_set.get(pk=second_closing.pk).original_ticket_id, second.pk
        )
        first.delete()
        second.delete()
        self.assertEqual(self._report()["data"], [["Accounts", 10.0]])

    def test_activity_after_closing_is_ignored(self):
        self._ticket(self.accounts, closed_after=[3], modified_after=50)

        self.assertEqual(self._report()["data"], [["Accounts", 3.0]])

    def test_last_closing_counts_for_a_reopened_ticket(self):
        self._ticket(self.accounts, closed_after=[3, 8], modified_after=50)

        self.assertEqual(self._report()["data"], [["Accounts", 8.0]])

    def test_closing_on_the_kanban_board_counts_for_a_reopened_ticket(self):
        ticket = self._ticket(
            self.accounts, closed_after=[3], status=Ticket.REOPENED_STATUS
        )
        self.client.force_login(self.user)
        self.client.post(
            reverse("helpdesk:kanban_update", args=[ticket.pk]),
            {"status": Ticket.CLOSED_STATUS},
            content_type="application/json",
        )
        expected = float((timezone.now() - self.CREATED).days)

        self.assertEqual(self._report()["data"][0][-1], expected)

    def test_closing_through_the_api_counts_for_a_reopened_ticket(self):
        ticket = self._ticket(
            self.accounts, closed_after=[3], status=Ticket.REOPENED_STATUS
        )
        self.client.force_login(self.user)
        self.client.patch(
            f"/api/tickets/{ticket.pk}/",
            {"status": Ticket.CLOSED_STATUS},
            content_type="application/json",
        )
        expected = float((timezone.now() - self.CREATED).days)

        self.assertEqual(self._report()["data"][0][-1], expected)

    def test_last_modification_is_used_without_a_recorded_closing(self):
        self._ticket(self.accounts, modified_after=5)

        self.assertEqual(self._report()["data"], [["Accounts", 5.0]])

    def test_tickets_that_are_not_closed_are_left_out(self):
        self._ticket(self.accounts, closed_after=[2])
        self._ticket(
            self.accounts,
            closed_after=[4],
            modified_after=90,
            status=Ticket.REOPENED_STATUS,
        )
        self._ticket(self.support, modified_after=90, status=Ticket.OPEN_STATUS)

        self.assertEqual(self._report()["data"], [["Accounts", 2.0]])

    def test_tickets_closed_the_same_day_take_zero_days(self):
        self._ticket(self.accounts, closed_after=[0])
        self._ticket(self.accounts, closed_after=[0])

        self.assertEqual(self._report()["data"], [["Accounts", 0.0]])

    def test_last_row_averages_over_all_tickets(self):
        self._ticket(self.accounts, closed_after=[10])
        for _ in range(3):
            self._ticket(self.support, closed_after=[2])

        context = self._report()

        self.assertEqual(context["total_data"], ["Average", "4.0"])
        self.assertEqual(context["chart_data"]["y_label"], "Days")

    def test_months_without_closed_tickets_are_empty(self):
        first = self._ticket(self.accounts, closed_after=[10])
        Ticket.objects.filter(pk=first.pk).update(
            created=datetime(2026, 1, 10, tzinfo=UTC),
        )
        FollowUp.objects.filter(ticket=first).update(
            date=datetime(2026, 1, 20, tzinfo=UTC)
        )
        self._ticket(self.accounts, closed_after=[0])
        self._ticket(self.support, closed_after=[2])
        self.client.force_login(self.user)
        url = reverse("helpdesk:run_report", args=["daysuntilticketclosedbymonth"])

        r = self.client.get(url)

        rows = [["Accounts", 10.0, None, 0.0], ["Support", None, None, 2.0]]
        self.assertEqual(r.context["headings"][1:], ["2026-1", "2026-2", "2026-3"])
        self.assertEqual(r.context["data"], rows)
        self.assertEqual(r.context["total_data"], ["Average", "10.0", None, "1.0"])
        self.assertEqual(
            [dataset["data"] for dataset in r.context["chart_data"]["datasets"]],
            [row[1:] for row in rows],
        )
        self.assertContains(r, "–</td>", count=4)

        content = self.client.get(url, {"format": "csv"}).content.decode("utf-8-sig")
        self.assertEqual(
            list(csv.reader(content.splitlines()))[1:],
            [
                ["Accounts", "10.0", "", "0.0"],
                ["Support", "", "", "2.0"],
                ["Average", "10.0", "", "1.0"],
            ],
        )

    def test_index_statistics_use_the_closing_date(self):
        self._ticket(self.accounts, closed_after=[3], modified_after=50)
        self._ticket(self.accounts, modified_after=5)

        stats = calc_basic_ticket_stats(Ticket.objects.all())

        self.assertEqual(stats["average_nbr_days_until_ticket_closed"], 4)


class FollowUpCountReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.queue = Queue.objects.create(title="Accounts", slug="accounts")
        cls.other_queue = Queue.objects.create(title="Support", slug="support")
        cls.ticket = Ticket.objects.create(
            title="Locked", queue=cls.queue, status=Ticket.OPEN_STATUS
        )
        cls.other_ticket = Ticket.objects.create(title="Slow", queue=cls.other_queue)
        for month in (1, 3):
            FollowUp.objects.create(
                ticket=cls.ticket,
                user=cls.user,
                comment="Looking into it",
                date=datetime(2026, month, 15, tzinfo=UTC),
            )
        FollowUp.objects.create(
            ticket=cls.other_ticket,
            comment="Any news?",
            date=datetime(2026, 2, 15, tzinfo=UTC),
        )
        FollowUp.objects.create(ticket=cls.ticket, user=cls.user, title="Assigned")
        FollowUp.objects.create(ticket=cls.ticket, user=cls.user, comment="")

    def setUp(self):
        self.client.force_login(self.user)

    def _get(self, report, **params):
        return self.client.get(reverse("helpdesk:run_report", args=[report]), params)

    def _totals(self, response):
        return {row[0]: sum(row[1:]) for row in response.context["data"]}

    def test_only_followups_with_a_comment_are_counted_by_author(self):
        name = self.user.get_full_name() or self.user.get_username()

        for report in ("userpriority", "userqueue", "userstatus", "usermonth"):
            with self.subTest(report=report):
                r = self._get(report, count="followups")

                self.assertEqual(self._totals(r), {name: 2, "No author": 1})

    def test_queue_reports_count_followups(self):
        for report in ("queuepriority", "queuestatus", "queuemonth"):
            with self.subTest(report=report):
                r = self._get(report, count="followups")

                self.assertEqual(self._totals(r), {"Accounts": 2, "Support": 1})
                self.assertEqual(
                    r.context["chart_data"]["y_label"], "Number of follow-ups"
                )

    def test_months_come_from_the_followup_dates(self):
        r = self._get("queuemonth", count="followups")

        self.assertEqual(r.context["headings"][1:], ["2026-1", "2026-2", "2026-3"])
        self.assertEqual(
            r.context["data"], [["Accounts", 1, 0, 1], ["Support", 0, 1, 0]]
        )

    def test_tickets_are_counted_by_default(self):
        for params in ({}, {"count": "tickets"}, {"count": "nonsense"}):
            with self.subTest(params=params):
                r = self._get("queuestatus", **params)

                self.assertEqual(self._totals(r), {"Accounts": 1, "Support": 1})

    def test_no_followups(self):
        FollowUp.objects.all().delete()

        for report in ("queuestatus", "queuemonth"):
            with self.subTest(report=report):
                r = self._get(report, count="followups")

                self.assertEqual(r.status_code, HTTPStatus.OK)
                self.assertEqual(r.context["data"], [])

    def test_days_until_closed_always_counts_tickets(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(status=Ticket.CLOSED_STATUS)

        r = self._get("daysuntilticketclosedbymonth", count="followups")

        self.assertFalse(r.context["count_followups"])
        self.assertEqual(r.context["chart_data"]["y_label"], "Days")
        self.assertNotContains(r, '?count=followups">Follow-ups')

    def test_saved_query_and_count_are_kept_in_links(self):
        saved = SavedSearch.objects.create(
            user=self.user,
            title="Accounts only",
            query=query_to_base64({"filtering": {"queue__id__in": [self.queue.pk]}}),
        )

        r = self._get("queuestatus", saved_query=saved.pk, count="followups")

        self.assertEqual(self._totals(r), {"Accounts": 2})
        params = f"?saved_query={saved.pk}&amp;count=followups"
        self.assertContains(
            r, reverse("helpdesk:run_report", args=["userpriority"]) + params
        )
        self.assertContains(r, f'href="?saved_query={saved.pk}">Tickets')
        self.assertContains(r, 'name="count" value="followups"')

    def test_inaccessible_queues_are_left_out(self):
        with mock.patch(
            "helpdesk.user.HelpdeskUser.accessible_queues",
            return_value=Queue.objects.filter(pk=self.queue.pk),
        ):
            r = self._get("queuestatus", count="followups")

        self.assertEqual(self._totals(r), {"Accounts": 2})

    def test_number_of_queries_does_not_grow_with_followups(self):
        with CaptureQueriesContext(connection) as before:
            self._get("userqueue", count="followups")
        for _ in range(5):
            FollowUp.objects.create(
                ticket=self.other_ticket,
                user=self.user,
                comment="More",
                date=datetime(2026, 2, 16, tzinfo=UTC),
            )
        with CaptureQueriesContext(connection) as after:
            self._get("userqueue", count="followups")

        self.assertEqual(len(after), len(before))

    def test_ticket_descriptions_are_not_loaded(self):
        with CaptureQueriesContext(connection) as queries:
            self._get("userqueue", count="followups")

        self.assertFalse(
            [query for query in queries if '"description"' in query["sql"]]
        )


class NaiveDatetimeReportTests(TestCase):
    REPORTS = (
        "userstatus",
        "userpriority",
        "userqueue",
        "usermonth",
        "queuemonth",
        "queuestatus",
        "queuepriority",
        "daysuntilticketclosedbymonth",
        "openedclosedbymonth",
    )

    def setUp(self):
        settings_override = override_settings(USE_TZ=False)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.user = get_staff_user()
        self.client.force_login(self.user)
        queue = Queue.objects.create(title="Accounts", slug="accounts")
        ticket = Ticket.objects.create(title="Ticket", queue=queue)
        FollowUp.objects.create(
            ticket=ticket,
            user=self.user,
            comment="Done",
            new_status=Ticket.CLOSED_STATUS,
            date=datetime(2026, 2, 28, 23, 59, tzinfo=UTC).replace(tzinfo=None),
        )
        Ticket.objects.filter(pk=ticket.pk).update(
            created=datetime(2026, 2, 1, tzinfo=UTC).replace(tzinfo=None),
            status=Ticket.CLOSED_STATUS,
        )

    def test_every_report_runs(self):
        february = {"date_from": "2026-02-01", "date_to": "2026-02-28"}
        for report in self.REPORTS:
            for params in ({}, february, {"count": "followups"}, {"format": "csv"}):
                with self.subTest(report=report, params=params):
                    r = self.client.get(
                        reverse("helpdesk:run_report", args=[report]), params
                    )

                    self.assertEqual(r.status_code, HTTPStatus.OK)
                    if "format" not in params:
                        self.assertTrue(r.context["data"])

    def test_presets_run(self):
        for period in ("30d", "90d", "year"):
            with self.subTest(period=period):
                r = self.client.get(
                    reverse("helpdesk:run_report", args=["queuemonth"]),
                    {"period": period},
                )

                self.assertEqual(r.status_code, HTTPStatus.OK)


class SystemMessageCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.queue = Queue.objects.create(
            title="Accounts", slug="accounts", escalate_days=1
        )

    def setUp(self):
        self.client.force_login(self.user)

    def _open(self):
        form = TicketForm(
            data={
                "queue": self.queue.pk,
                "title": "Locked",
                "body": "Help",
                "priority": 3,
                "submitter_email": "customer@example.com",
            },
            queue_choices=[(self.queue.pk, self.queue.title)],
        )
        self.assertTrue(form.is_valid(), form.errors)
        return form.save(user=self.user)

    def _assert_counted(self, expected):
        url = reverse("helpdesk:run_report", args=["queuestatus"])
        data = self.client.get(url, {"count": "followups"}).context["data"]
        self.assertEqual(sum(sum(row[1:]) for row in data), expected)

    def test_opening_messages_are_left_out_after_a_merge(self):
        ticket, merged = self._open(), self._open()
        Ticket.objects.filter(pk=ticket.pk).update(
            created=ticket.created - timedelta(days=5)
        )
        ticket.followup_set.update(date=ticket.created - timedelta(days=5))
        self._assert_counted(0)

        self.client.post(
            f"{reverse('helpdesk:merge_tickets')}"
            f"?tickets={ticket.pk}&tickets={merged.pk}",
            {"chosen_ticket": ticket.pk},
        )

        self.assertEqual(ticket.followup_set.count(), 2)
        self._assert_counted(0)

    def test_opening_email_is_left_out(self):
        message = EmailMessage()
        message["Message-Id"] = "<1@example.com>"
        create_object_from_email_message(
            message=message,
            ticket_id=None,
            payload={
                "body": "Help",
                "subject": "Locked",
                "queue": self.queue,
                "sender_email": "customer@example.com",
                "priority": 3,
            },
            files=[],
            logger=logging.getLogger("helpdesk"),
        )

        self.assertEqual(FollowUp.objects.count(), 1)
        self._assert_counted(0)

    def test_only_escalations_by_the_command_are_left_out(self):
        ticket = Ticket.objects.create(title="Locked", queue=self.queue)
        ticket.created -= timedelta(days=5)
        ticket.save()

        call_command("escalate_tickets", queues=[self.queue.slug])

        self.assertEqual(ticket.followup_set.count(), 1)
        self._assert_counted(0)

        followup = ticket.followup_set.create(user=self.user, comment="Urgent")
        followup.ticketchange_set.create(field="Priority", old_value=2, new_value=1)
        self._assert_counted(1)


class ReportDateRangeTests(TestCase):
    NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)

    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.queue = Queue.objects.create(title="Accounts", slug="accounts")

    def setUp(self):
        self.client.force_login(self.user)
        patcher = mock.patch("django.utils.timezone.now", return_value=self.NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ticket(self, *created, **fields):
        ticket = Ticket.objects.create(title="Ticket", queue=self.queue)
        Ticket.objects.filter(pk=ticket.pk).update(
            created=datetime(*created, tzinfo=UTC), **fields
        )
        return ticket

    def _get(self, report="queuestatus", **params):
        return self.client.get(reverse("helpdesk:run_report", args=[report]), params)

    def _count(self, response):
        return sum(sum(row[1:]) for row in response.context["data"])

    def test_presets(self):
        for created in (
            (2026, 6, 15),
            (2026, 5, 17),
            (2026, 5, 16, 23, 59),
            (2026, 3, 18),
            (2026, 3, 17, 23, 59),
            (2026, 1, 1),
            (2025, 12, 31, 23, 59),
        ):
            self._ticket(*created)

        for period, expected, label in (
            ("30d", 2, "Last 30 days"),
            ("90d", 4, "Last 90 days"),
            ("year", 6, "This year"),
            ("", 7, "All time"),
        ):
            with self.subTest(period=period):
                r = self._get(period=period)

                self.assertEqual(self._count(r), expected)
                self.assertEqual(r.context["date_range_label"], label)

    def test_custom_range_includes_both_days(self):
        for created in (
            (2026, 1, 31, 23, 59),
            (2026, 2, 1),
            (2026, 2, 28, 23, 59),
            (2026, 3, 1),
        ):
            self._ticket(*created)

        for params, expected in (
            ({"date_from": "2026-02-01", "date_to": "2026-02-28"}, 2),
            ({"date_from": "2026-02-01"}, 3),
            ({"date_to": "2026-02-28"}, 3),
        ):
            with self.subTest(params=params):
                self.assertEqual(self._count(self._get(**params)), expected)

    def test_followups_are_filtered_by_their_own_date(self):
        ticket = self._ticket(2026, 1, 5)
        for month in (1, 6):
            FollowUp.objects.create(
                ticket=ticket,
                comment="Hello",
                date=datetime(2026, month, 10, tzinfo=UTC),
            )

        r = self._get("queuemonth", count="followups", period="30d")

        self.assertEqual(r.context["headings"][1:], ["2026-6"])
        self.assertEqual(self._count(r), 1)

    def test_days_until_closed_uses_the_opening_date(self):
        for month in (1, 6):
            ticket = self._ticket(2026, month, 1, status=Ticket.CLOSED_STATUS)
            FollowUp.objects.create(
                ticket=ticket,
                new_status=Ticket.CLOSED_STATUS,
                date=datetime(2026, month, 4, tzinfo=UTC),
            )
            Ticket.objects.filter(pk=ticket.pk).update(
                created=datetime(2026, month, 1, tzinfo=UTC),
                status=Ticket.CLOSED_STATUS,
            )

        r = self._get("daysuntilticketclosedbymonth", period="30d")

        self.assertEqual(r.context["headings"][1:], ["2026-6"])
        self.assertEqual(r.context["data"], [["Accounts", 3.0]])

    def test_dates_follow_the_active_timezone(self):
        self._ticket(2026, 2, 1, 5)

        with timezone.override("Pacific/Honolulu"):
            january = self._get(
                "queuemonth", date_from="2026-01-31", date_to="2026-01-31"
            )
            february = self._get("queuemonth", date_from="2026-02-01")

        self.assertEqual(january.context["headings"][1:], ["2026-1"])
        self.assertEqual(self._count(january), 1)
        self.assertEqual(self._count(february), 0)

    def test_invalid_range_is_reported_and_dropped(self):
        self._ticket(2026, 6, 1)
        for params, message in (
            (
                {"date_from": "2026-03-01", "date_to": "2026-02-01"},
                "The start date must not be after the end date.",
            ),
            ({"date_from": "yesterday"}, "Enter a valid date."),
            ({"date_to": "9999-12-31"}, "Ensure this value is less than"),
            ({"period": "decade"}, "Select a valid choice."),
        ):
            with self.subTest(params=params):
                r = self._get(count="followups", **params)

                url = reverse("helpdesk:run_report", args=["queuestatus"])
                self.assertRedirects(
                    r, f"{url}?count=followups", fetch_redirect_response=False
                )
                self.assertContains(self.client.get(r.url), message)

    def test_range_combines_with_a_saved_query(self):
        other_queue = Queue.objects.create(title="Support", slug="support")
        self._ticket(2026, 6, 1)
        self._ticket(2026, 1, 1)
        self._ticket(2026, 6, 1, queue=other_queue)
        saved = SavedSearch.objects.create(
            user=self.user,
            title="Accounts only",
            query=query_to_base64({"filtering": {"queue__id__in": [self.queue.pk]}}),
        )

        r = self._get(saved_query=saved.pk, period="30d")

        self.assertEqual(self._count(r), 1)

    def test_range_is_kept_in_links_and_forms(self):
        self._ticket(2026, 6, 1)
        SavedSearch.objects.create(
            user=self.user, title="Any", query=query_to_base64({})
        )

        r = self._get(count="followups", period="30d")

        self.assertContains(r, 'href="?period=30d">Tickets')
        self.assertContains(r, 'href="?count=followups&amp;period=year"')
        self.assertContains(r, 'name="period" value="30d"', count=1)
        self.assertContains(r, 'name="count" value="followups"', count=2)


class ReportCsvTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.accounts = Queue.objects.create(title="Comptabilité, Paris", slug="a")
        cls.support = Queue.objects.create(title="Support", slug="support")
        for queue, month in (
            (cls.accounts, 1),
            (cls.accounts, 2),
            (cls.support, 2),
        ):
            ticket = Ticket.objects.create(title="Ticket", queue=queue)
            FollowUp.objects.create(
                ticket=ticket,
                user=cls.user,
                comment="Hello",
                date=datetime(2026, 3, 1, tzinfo=UTC),
            )
            Ticket.objects.filter(pk=ticket.pk).update(
                created=datetime(2026, month, 15, tzinfo=UTC)
            )

    def _get(self, report="queuemonth", **params):
        self.client.force_login(self.user)
        return self.client.get(
            reverse("helpdesk:run_report", args=[report]), {"format": "csv", **params}
        )

    def _rows(self, response):
        return list(csv.reader(response.content.decode("utf-8-sig").splitlines()))

    def test_csv_holds_the_report_table(self):
        r = self._get()

        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(
            r["Content-Disposition"],
            f'attachment; filename="queuemonth-{timezone.localdate()}.csv"',
        )
        self.assertTrue(r.content.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(
            self._rows(r),
            [
                ["Queue", "2026-1", "2026-2"],
                ["Comptabilité, Paris", "1", "1"],
                ["Support", "0", "1"],
                ["Total", "1", "2"],
            ],
        )

    def test_csv_uses_the_current_filters(self):
        saved = SavedSearch.objects.create(
            user=self.user,
            title="Support only",
            query=query_to_base64({"filtering": {"queue__id__in": [self.support.pk]}}),
        )

        by_date = self._get(date_from="2026-02-01")
        by_query = self._get(saved_query=saved.pk)
        followups = self._get(count="followups")

        self.assertEqual(self._rows(by_date)[-1], ["Total", "2"])
        self.assertEqual(
            self._rows(by_query),
            [["Queue", "2026-2"], ["Support", "1"], ["Total", "1"]],
        )
        self.assertEqual(self._rows(followups)[0], ["Queue", "2026-3"])
        self.assertIn("queuemonth-followups-", followups["Content-Disposition"])

    def test_every_report_can_be_downloaded(self):
        Ticket.objects.update(status=Ticket.CLOSED_STATUS)

        for report in (
            "userpriority",
            "userqueue",
            "userstatus",
            "usermonth",
            "queuepriority",
            "queuestatus",
            "queuemonth",
            "daysuntilticketclosedbymonth",
            "openedclosedbymonth",
        ):
            with self.subTest(report=report):
                rows = self._rows(self._get(report))

                self.assertGreater(len(rows), 2)
                self.assertEqual({len(row) for row in rows}, {len(rows[0])})

    def test_formulas_are_escaped(self):
        Queue.objects.filter(pk=self.support.pk).update(title="=1+1")

        names = [row[0] for row in self._rows(self._get())]

        self.assertIn("'=1+1", names)
        self.assertNotIn("=1+1", names)

    def test_invalid_range_shows_the_page_instead_of_a_file(self):
        r = self._get(date_from="yesterday")

        self.assertRedirects(
            r, reverse("helpdesk:run_report", args=["queuemonth"]) + "?"
        )

    def test_anonymous_user_cannot_download(self):
        url = reverse("helpdesk:run_report", args=["queuemonth"]) + "?format=csv"

        self.assertEqual(self.client.get(url).status_code, HTTPStatus.FOUND)

    def test_page_links_to_the_csv_with_the_current_filters(self):
        r = self._get(format="", count="followups")

        self.assertContains(r, "format=csv")
        self.assertContains(r, "count=followups")
        self.assertEqual(r["Content-Type"], "text/html; charset=utf-8")


class OpenedClosedReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_staff_user()
        cls.queue = Queue.objects.create(title="Accounts", slug="accounts")
        cls.other_queue = Queue.objects.create(title="Support", slug="support")

    def setUp(self):
        self.client.force_login(self.user)

    def _ticket(self, opened, closed=(), status=None, queue=None):
        ticket = Ticket.objects.create(title="Ticket", queue=queue or self.queue)
        for date in closed:
            FollowUp.objects.create(
                ticket=ticket,
                new_status=Ticket.CLOSED_STATUS,
                date=datetime(*date, tzinfo=UTC),
            )
        if status is None:
            status = Ticket.CLOSED_STATUS if closed else Ticket.OPEN_STATUS
        Ticket.objects.filter(pk=ticket.pk).update(
            created=datetime(*opened, tzinfo=UTC), status=status
        )
        return ticket

    def _get(self, **params):
        return self.client.get(
            reverse("helpdesk:run_report", args=["openedclosedbymonth"]), params
        )

    def _table(self, response):
        context = response.context
        return [context["headings"][1:], *context["data"], context["total_data"]]

    def test_opened_closed_and_backlog(self):
        self._ticket((2026, 1, 5), closed=[(2026, 3, 5)])
        self._ticket((2026, 1, 6), closed=[(2026, 1, 9)])
        self._ticket((2026, 1, 7))
        self._ticket((2026, 2, 7))

        self.assertEqual(
            self._table(self._get()),
            [
                ["2026-1", "2026-2", "2026-3"],
                ["Opened", 3, 1, 0],
                ["Closed", 1, 0, 1],
                ["Change in backlog", "2", "1", "-1"],
            ],
        )

    def test_ticket_closed_twice_counts_once_in_the_last_month(self):
        self._ticket((2026, 1, 5), closed=[(2026, 1, 9), (2026, 3, 9)])

        self.assertEqual(self._table(self._get())[2], ["Closed", 0, 0, 1])

    def test_reopened_ticket_is_not_closed(self):
        self._ticket((2026, 1, 5), closed=[(2026, 1, 9)], status=Ticket.REOPENED_STATUS)

        self.assertEqual(self._table(self._get())[2], ["Closed", 0])

    def test_duplicates_are_left_out(self):
        self._ticket((2026, 1, 5))
        self._ticket((2026, 1, 5), status=Ticket.DUPLICATE_STATUS)

        self.assertEqual(self._table(self._get())[1], ["Opened", 1])

    def test_date_range_applies_to_each_date_separately(self):
        self._ticket((2026, 1, 5), closed=[(2026, 3, 5)])
        self._ticket((2026, 3, 1), closed=[(2026, 4, 1)])

        r = self._get(date_from="2026-03-01", date_to="2026-03-31")

        self.assertEqual(
            self._table(r),
            [["2026-3"], ["Opened", 1], ["Closed", 1], ["Change in backlog", "0"]],
        )

    def test_months_follow_the_active_timezone(self):
        self._ticket((2026, 2, 1, 5), closed=[(2026, 3, 1, 5)])

        with timezone.override("Pacific/Honolulu"):
            r = self._get()

        self.assertEqual(self._table(r)[0], ["2026-1", "2026-2"])

    def test_queue_permissions_and_saved_query(self):
        self._ticket((2026, 1, 5))
        self._ticket((2026, 1, 5), queue=self.other_queue)
        saved = SavedSearch.objects.create(
            user=self.user,
            title="Accounts only",
            query=query_to_base64({"filtering": {"queue__id__in": [self.queue.pk]}}),
        )

        self.assertEqual(self._table(self._get())[1], ["Opened", 2])
        self.assertEqual(self._table(self._get(saved_query=saved.pk))[1], ["Opened", 1])
        with mock.patch(
            "helpdesk.user.HelpdeskUser.accessible_queues",
            return_value=Queue.objects.filter(pk=self.queue.pk),
        ):
            self.assertEqual(self._table(self._get())[1], ["Opened", 1])

    def test_negative_backlog_stays_a_number_in_the_csv(self):
        self._ticket((2026, 1, 5), closed=[(2026, 2, 5)])

        r = self._get(format="csv", date_from="2026-02-01")

        self.assertIn("Change in backlog,-1", r.content.decode())

    def test_no_dates_in_range(self):
        self._ticket((2026, 1, 5))

        r = self._get(date_from="2026-05-01")

        self.assertEqual(r.status_code, HTTPStatus.OK)
        self.assertEqual(r.context["data"], [])

    def test_followup_count_is_ignored(self):
        self._ticket((2026, 1, 5))

        r = self._get(count="followups")

        self.assertFalse(r.context["can_count_followups"])
        self.assertEqual(self._table(r)[1], ["Opened", 1])
        self.assertContains(r, "By the date tickets were opened or closed.")

    def test_report_is_linked_from_the_index(self):
        self._ticket((2026, 1, 5))

        r = self.client.get(reverse("helpdesk:report_index"))

        self.assertContains(
            r, reverse("helpdesk:run_report", args=["openedclosedbymonth"])
        )
