from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from helpdesk.models import FollowUp, KBCategory, KBItem, Queue, Ticket
from helpdesk.query import query_to_base64

from .helpers import get_staff_user


class QueryTests(TestCase):
    def setUp(self):
        # self.maxDiff = None
        self.queue = Queue.objects.create(
            title="Test queue",
            slug="test_queue",
            allow_public_submission=True,
        )
        self.queue.save()
        cat = KBCategory.objects.create(
            title="Test Cat",
            slug="test_cat",
            description="This is a test category",
            queue=self.queue,
        )
        cat.save()
        self.kbitem1 = KBItem.objects.create(
            category=cat,
            title="KBItem 1",
            question="What?",
            answer="A KB Item",
        )
        self.user = get_staff_user()
        self.ticket1 = Ticket.objects.create(
            title="unassigned to kbitem",
            queue=self.queue,
            description="lol",
        )
        self.ticket1.save()
        self.ticket2 = Ticket.objects.create(
            title="assigned to kbitem",
            queue=self.queue,
            description="lol",
            kbitem=self.kbitem1,
        )
        self.ticket2.save()

    def loginUser(self, is_staff=True):
        """Create a staff user and login"""
        User = get_user_model()
        self.user = User.objects.create(
            username="User_1",
            is_staff=is_staff,
        )
        self.user.set_password("pass")
        self.user.save()
        self.client.login(username="User_1", password="pass")

    def test_query_basic(self):
        self.loginUser()
        query = query_to_base64({})
        response = self.client.get(
            reverse("helpdesk:datatables_ticket_list", args=[query])
        )
        resp_json = response.json()
        self.assertEqual(
            resp_json,
            {
                "data": [
                    {
                        "ticket": "1 [test_queue-1]",
                        "id": 1,
                        "priority": 3,
                        "priority_badge_class": "success",
                        "title": "unassigned to kbitem",
                        "queue": {"title": "Test queue", "id": 1},
                        "status": "Open",
                        "status_badge_class": "danger",
                        "created": self.ticket1.created.isoformat().replace(
                            "+00:00", "Z"
                        ),
                        "due_date": None,
                        "assigned_to": "None",
                        "submitter": None,
                        "last_followup": None,
                        "row_class": "",
                        "time_spent": "",
                        "kbitem": "",
                    },
                    {
                        "ticket": "2 [test_queue-2]",
                        "id": 2,
                        "priority": 3,
                        "priority_badge_class": "success",
                        "title": "assigned to kbitem",
                        "queue": {"title": "Test queue", "id": 1},
                        "status": "Open",
                        "status_badge_class": "danger",
                        "created": self.ticket2.created.isoformat().replace(
                            "+00:00", "Z"
                        ),
                        "due_date": None,
                        "assigned_to": "None",
                        "submitter": None,
                        "last_followup": None,
                        "row_class": "",
                        "time_spent": "",
                        "kbitem": "KBItem 1",
                    },
                ],
                "recordsFiltered": 2,
                "recordsTotal": 2,
                "draw": 0,
            },
        )

    def test_query_by_kbitem(self):
        self.loginUser()
        query = query_to_base64({"filtering": {"kbitem__in": [self.kbitem1.pk]}})
        response = self.client.get(
            reverse("helpdesk:datatables_ticket_list", args=[query])
        )
        resp_json = response.json()
        self.assertEqual(
            resp_json,
            {
                "data": [
                    {
                        "ticket": "2 [test_queue-2]",
                        "id": 2,
                        "priority": 3,
                        "priority_badge_class": "success",
                        "title": "assigned to kbitem",
                        "queue": {"title": "Test queue", "id": 1},
                        "status": "Open",
                        "status_badge_class": "danger",
                        "created": resp_json["data"][0]["created"],
                        "due_date": None,
                        "assigned_to": "None",
                        "submitter": None,
                        "last_followup": None,
                        "row_class": "",
                        "time_spent": "",
                        "kbitem": "KBItem 1",
                    }
                ],
                "recordsFiltered": 1,
                "recordsTotal": 1,
                "draw": 0,
            },
        )

    def test_query_by_no_kbitem(self):
        self.loginUser()
        query = query_to_base64({"filtering_null": {"kbitem__isnull": True}})
        response = self.client.get(
            reverse("helpdesk:datatables_ticket_list", args=[query])
        )
        resp_json = response.json()
        self.assertEqual(
            resp_json,
            {
                "data": [
                    {
                        "ticket": "1 [test_queue-1]",
                        "id": 1,
                        "priority": 3,
                        "priority_badge_class": "success",
                        "title": "unassigned to kbitem",
                        "queue": {"title": "Test queue", "id": 1},
                        "status": "Open",
                        "status_badge_class": "danger",
                        "created": resp_json["data"][0]["created"],
                        "due_date": None,
                        "assigned_to": "None",
                        "submitter": None,
                        "last_followup": None,
                        "row_class": "",
                        "time_spent": "",
                        "kbitem": "",
                    }
                ],
                "recordsFiltered": 1,
                "recordsTotal": 1,
                "draw": 0,
            },
        )

    def test_query_rejects_unallowed_filtering_key(self):
        """A staff user must not be able to filter on arbitrary related-model
        fields (e.g. another user's password hash) via `filtering`."""
        self.loginUser()
        query = query_to_base64(
            {"filtering": {"assigned_to__password__startswith": "pbkdf2"}}
        )
        response = self.client.get(
            reverse("helpdesk:datatables_ticket_list", args=[query])
        )
        self.assertEqual(response.status_code, 400)

    def test_query_rejects_unallowed_filtering_null_key(self):
        self.loginUser()
        query = query_to_base64(
            {"filtering_null": {"assigned_to__password__isnull": True}}
        )
        response = self.client.get(
            reverse("helpdesk:datatables_ticket_list", args=[query])
        )
        self.assertEqual(response.status_code, 400)

    def test_query_rejects_unallowed_sorting_key_on_datatables(self):
        self.loginUser()
        query = query_to_base64({"sorting": "queue__email_box_pass"})
        response = self.client.get(
            reverse("helpdesk:datatables_ticket_list", args=[query])
        )
        self.assertEqual(response.status_code, 400)

    def test_query_rejects_unallowed_sorting_key_on_timeline(self):
        """Regression test: unlike datatables_ticket_list, timeline_ticket_list
        has no second, allowlisted order_by() to neutralize an injected sort,
        so __run__ itself must reject it."""
        self.loginUser()
        query = query_to_base64({"sorting": "queue__email_box_pass"})
        response = self.client.get(
            reverse("helpdesk:timeline_ticket_list", args=[query])
        )
        self.assertEqual(response.status_code, 400)

    def test_query_allows_known_sorting_key_on_timeline(self):
        self.loginUser()
        query = query_to_base64({"sorting": "queue"})
        response = self.client.get(
            reverse("helpdesk:timeline_ticket_list", args=[query])
        )
        self.assertEqual(response.status_code, 200)

    def test_query_allows_new_sorting_keys_on_timeline(self):
        self.loginUser()
        for sorting in ("id", "due_date", "submitter_email", "last_followup"):
            for sortreverse in (False, True):
                with self.subTest(sorting=sorting, sortreverse=sortreverse):
                    query = query_to_base64(
                        {"sorting": sorting, "sortreverse": sortreverse}
                    )
                    response = self.client.get(
                        reverse("helpdesk:timeline_ticket_list", args=[query])
                    )
                    self.assertEqual(response.status_code, 200)

    def test_query_date_range_includes_whole_days(self):
        self.loginUser()
        day = timezone.now().replace(hour=15, minute=30)
        Ticket.objects.filter(pk=self.ticket1.pk).update(created=day)
        Ticket.objects.filter(pk=self.ticket2.pk).update(
            created=day + timezone.timedelta(days=1)
        )
        date = day.date().isoformat()
        cases = [
            ({"created__lte": date}, [self.ticket1.pk]),
            ({"created__gte": date, "created__lte": date}, [self.ticket1.pk]),
            ({"created__gte": date}, [self.ticket1.pk, self.ticket2.pk]),
        ]
        for filtering, expected in cases:
            with self.subTest(filtering=filtering):
                query = query_to_base64({"filtering": filtering, "sorting": "id"})
                response = self.client.get(
                    reverse("helpdesk:datatables_ticket_list", args=[query])
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [row["id"] for row in response.json()["data"]], expected
                )

    def test_query_sorts_datatables_by_last_followup(self):
        self.loginUser()
        FollowUp.objects.create(
            ticket=self.ticket1,
            date=timezone.now() - timezone.timedelta(days=2),
        )
        FollowUp.objects.create(
            ticket=self.ticket2,
            date=timezone.now() - timezone.timedelta(days=1),
        )
        for sortreverse, expected_order in [(False, [1, 2]), (True, [2, 1])]:
            with self.subTest(sortreverse=sortreverse):
                query = query_to_base64(
                    {"sorting": "last_followup", "sortreverse": sortreverse}
                )
                response = self.client.get(
                    reverse("helpdesk:datatables_ticket_list", args=[query])
                )
                self.assertEqual(response.status_code, 200)
                resp_json = response.json()
                self.assertEqual(
                    [row["id"] for row in resp_json["data"]], expected_order
                )
