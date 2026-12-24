import logging
import re
from email.message import EmailMessage
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core import mail
from django.db import connection
from django.test import TestCase

from helpdesk import settings as helpdesk_settings
from helpdesk.email import create_object_from_email_message
from helpdesk.models import EmailTemplate, Queue, Ticket, TicketCC
from helpdesk.update_ticket import update_ticket


class ReopenedNotificationTests(TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                helpdesk_settings,
                "HELPDESK_NOTIFY_SUBMITTER_FOR_ALL_TICKET_CHANGES",
                False,
            )
        )
        self.enterContext(
            patch.object(
                helpdesk_settings, "HELPDESK_PRIVATE_FOLLOWUP_MEANS_NO_EMAILS", False
            )
        )
        self.queue = Queue.objects.create(
            title="Support",
            slug="support",
            locale="en",
            email_address="support@example.com",
            enable_notifications_on_email_events=True,
        )
        self.staff = get_user_model().objects.create_user(
            username="agent", email="agent@example.com", is_staff=True
        )
        self.owner = get_user_model().objects.create_user(
            username="owner", email="owner@example.com", is_staff=True
        )
        self.ticket = Ticket.objects.create(
            title="Printer problem",
            queue=self.queue,
            status=Ticket.CLOSED_STATUS,
            assigned_to=self.owner,
            submitter_email="customer@example.com",
        )
        TicketCC.objects.create(ticket=self.ticket, email="watcher@example.com")
        mail.outbox.clear()

    def reopen(self, **kwargs):
        return update_ticket(
            self.staff,
            self.ticket,
            new_status=Ticket.REOPENED_STATUS,
            **kwargs,
        )

    def reply(self, **headers):
        message = EmailMessage()
        message["To"] = self.queue.email_address
        message["Message-Id"] = "<customer-reply@example.com>"
        for name, value in headers.items():
            message[name] = value
        create_object_from_email_message(
            message=message,
            ticket_id=self.ticket.pk,
            payload={
                "queue": self.queue,
                "sender_email": self.ticket.submitter_email,
                "subject": self.ticket.title,
                "body": "The printer is still broken.",
                "priority": 3,
            },
            files=[],
            logger=logging.getLogger("helpdesk"),
        )
        self.ticket.refresh_from_db()
        return self.ticket.followup_set.latest("date")

    def test_public_reopen_without_comment_notifies_all_roles(self):
        followup = self.reopen(public=True)

        self.assertEqual(
            followup.email_recipients,
            ["customer@example.com", "owner@example.com", "watcher@example.com"],
        )
        self.assertEqual(len(mail.outbox), 3)
        for message in mail.outbox:
            self.assertIn("(Reopened)", message.subject)
            self.assertIn("reopened", message.body)

    def test_reopened_emails_keep_the_details_of_updated_emails(self):
        self.ticket.description = "It prints blank pages."
        self.ticket.save()

        for comment in ("", "The printer is still broken."):
            with self.subTest(comment=comment):
                self.ticket.status = Ticket.CLOSED_STATUS
                self.ticket.save()
                mail.outbox.clear()

                self.reopen(public=True, comment=comment)

                messages = {message.to[0]: message for message in mail.outbox}
                self.assertEqual(len(messages), 3)
                for address, message in messages.items():
                    html = message.alternatives[0].content
                    for content in (message.body, html):
                        self.assertEqual(
                            "The following comment was added" in content, bool(comment)
                        )
                        if address == self.ticket.submitter_email:
                            self.assertIn("keep the subject intact", content)
                            continue
                        for detail in (
                            "Queue",
                            self.queue.title,
                            self.ticket.submitter_email,
                            self.ticket.get_priority_display(),
                            str(self.ticket.get_status),
                            self.owner.username,
                            self.ticket.description,
                        ):
                            self.assertIn(detail, content)

    def test_reopened_templates_use_the_same_variables_as_updated_templates(self):
        for updated in EmailTemplate.objects.filter(
            template_name__startswith="updated_"
        ):
            name = updated.template_name.replace("updated_", "reopened_")
            reopened = EmailTemplate.objects.get(
                template_name=name, locale=updated.locale
            )
            for field in ("plain_text", "html"):
                with self.subTest(name=name, locale=updated.locale, field=field):
                    variables, expected = (
                        set(re.findall(r"{{.*?}}", getattr(template, field)))
                        for template in (reopened, updated)
                    )
                    self.assertLessEqual(expected | {"{{ comment }}"}, variables)
                    self.assertIn("{% if comment %}", getattr(reopened, field))

    def test_reopen_and_reassign_uses_reopened_subject_for_submitter(self):
        new_owner = get_user_model().objects.create_user(
            username="new-owner", email="new-owner@example.com", is_staff=True
        )

        self.reopen(public=True, owner=new_owner.pk)

        subjects = {message.to[0]: message.subject for message in mail.outbox}
        self.assertIn("(Reopened)", subjects[self.ticket.submitter_email])
        self.assertIn("(Assigned To You)", subjects[new_owner.email])

    def test_reassign_without_reopening_keeps_updated_subject_for_submitter(self):
        new_owner = get_user_model().objects.create_user(
            username="new-owner", email="new-owner@example.com", is_staff=True
        )

        update_ticket(
            self.staff,
            self.ticket,
            owner=new_owner.pk,
            public=True,
            comment="Another agent will handle this ticket.",
        )

        subjects = {message.to[0]: message.subject for message in mail.outbox}
        self.assertIn("(Updated)", subjects[self.ticket.submitter_email])
        self.assertIn("(Assigned To You)", subjects[new_owner.email])

    def test_private_reopen_does_not_notify_customer_or_external_cc(self):
        followup = self.reopen(public=False)

        self.assertEqual(followup.email_recipients, ["owner@example.com"])
        self.assertIn("(Reopened)", mail.outbox[0].subject)

    def test_private_reopen_respects_no_emails_setting(self):
        with patch.object(
            helpdesk_settings, "HELPDESK_PRIVATE_FOLLOWUP_MEANS_NO_EMAILS", True
        ):
            followup = self.reopen(public=False)

        self.assertEqual(followup.email_recipients, [])
        self.assertEqual(mail.outbox, [])

    def test_reopened_templates_fall_back_to_locale_less_templates(self):
        EmailTemplate.objects.filter(
            template_name__startswith="reopened_", locale="en"
        ).delete()

        self.reopen(public=True)

        self.assertEqual(len(mail.outbox), 3)
        self.assertTrue(all("(Reopened)" in message.subject for message in mail.outbox))

    def test_reopened_templates_cover_existing_email_locales(self):
        locales = set(
            EmailTemplate.objects.filter(template_name="updated_submitter").values_list(
                "locale", flat=True
            )
        )
        for role in ("submitter", "owner", "cc"):
            with self.subTest(role=role):
                self.assertEqual(
                    set(
                        EmailTemplate.objects.filter(
                            template_name=f"reopened_{role}"
                        ).values_list("locale", flat=True)
                    ),
                    locales | {None},
                )

    def test_localized_reopened_templates_render_for_every_email_locale(self):
        subjects = {
            "en": "(Reopened)",
            "cs": "(Znovu otevřeno)",
            "de": "(Wieder geöffnet)",
            "es": "(Reabierto)",
            "fi": "(Avattu uudelleen)",
            "fr": "(Rouvert)",
            "it": "(Riaperto)",
            "pl": "(Ponownie otwarte)",
            "ru": "(Открыта повторно)",
            "zh": "(已重新打开)",
        }
        for locale, subject in subjects.items():
            with self.subTest(locale=locale):
                self.queue.locale = locale
                self.queue.save()
                self.ticket.status = Ticket.CLOSED_STATUS
                self.ticket.save()
                mail.outbox.clear()

                self.reopen(public=True, comment="The printer is still broken.")

                self.assertEqual(len(mail.outbox), 3)
                for message in mail.outbox:
                    self.assertIn(subject, message.subject)
                    self.assertIn("The printer is still broken.", message.body)
                    self.assertIn(
                        "The printer is still broken.", message.alternatives[0].content
                    )

    def test_upgrade_adds_missing_templates_without_overwriting_customizations(self):
        EmailTemplate.objects.filter(template_name__startswith="reopened_").delete()
        custom = EmailTemplate.objects.create(
            pk=10000,
            template_name="reopened_submitter",
            locale="en",
            subject="Custom reopened notice",
            heading="Custom heading",
            plain_text="Custom text",
            html="<p>Custom HTML</p>",
        )
        migration = import_module("helpdesk.migrations.0045_reopened_email_templates")
        editor = SimpleNamespace(connection=connection)

        migration.add_reopened_templates(apps, editor)
        migration.add_reopened_templates(apps, editor)

        custom.refresh_from_db()
        self.assertEqual(custom.subject, "Custom reopened notice")
        self.assertEqual(custom.html, "<p>Custom HTML</p>")
        self.assertEqual(
            EmailTemplate.objects.filter(template_name__startswith="reopened_").count(),
            33,
        )

    def test_inbound_reopen_uses_reopened_templates_and_records_recipients(self):
        followup = self.reply()

        self.assertEqual(self.ticket.status, Ticket.REOPENED_STATUS)
        self.assertEqual(followup.new_status, Ticket.REOPENED_STATUS)
        self.assertEqual(
            followup.email_recipients,
            ["customer@example.com", "owner@example.com", "watcher@example.com"],
        )
        for message in mail.outbox:
            self.assertIn("(Reopened)", message.subject)
            self.assertEqual(message.extra_headers["Auto-Submitted"], "auto-replied")

    def test_later_inbound_reply_uses_updated_templates(self):
        self.reply()
        mail.outbox.clear()

        followup = self.reply()

        self.assertIsNone(followup.new_status)
        self.assertEqual(len(mail.outbox), 3)
        self.assertTrue(all("(Updated)" in message.subject for message in mail.outbox))

    def test_inbound_reopen_setting_is_preserved(self):
        with patch.object(helpdesk_settings, "EMAIL_REOPEN_STATUSES", ()):
            followup = self.reply()

        self.assertEqual(self.ticket.status, Ticket.CLOSED_STATUS)
        self.assertIsNone(followup.new_status)
        self.assertTrue(all("(Updated)" in message.subject for message in mail.outbox))

    def test_autoreply_does_not_reopen_or_send_notifications(self):
        followup = self.reply(**{"Auto-Submitted": "auto-replied"})

        self.assertEqual(self.ticket.status, Ticket.CLOSED_STATUS)
        self.assertIsNone(followup.new_status)
        self.assertEqual(followup.email_recipients, [])
        self.assertEqual(mail.outbox, [])
