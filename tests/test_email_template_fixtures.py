from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.core.management import call_command
from django.db import connection
from django.test import TestCase

from helpdesk.models import EmailTemplate


class EmailTemplateFixtureTests(TestCase):
    def setUp(self):
        EmailTemplate.objects.all().delete()

    def legacy_upgrade(self):
        for pk, locale in ((161, "en"), (162, "fr")):
            EmailTemplate.objects.create(
                pk=pk,
                template_name="merged",
                locale=locale,
                subject=f"Custom merged subject ({locale})",
                heading="Custom merged heading",
                plain_text="Custom merged body",
                html="<p>Custom merged body</p>",
            )
        EmailTemplate.objects.create(
            pk=170,
            template_name="operator_notice",
            locale="en",
            subject="Custom operator notice",
            heading="Custom heading",
            plain_text="Custom body",
            html="<p>Custom body</p>",
        )
        existing = list(EmailTemplate.objects.order_by("pk").values())
        migration = import_module("helpdesk.migrations.0045_reopened_email_templates")
        migration.add_reopened_templates(apps, SimpleNamespace(connection=connection))
        return existing

    def test_reloading_fixture_after_upgrade_preserves_unrelated_templates(self):
        existing = self.legacy_upgrade()

        call_command("loaddata", "emailtemplate.json", verbosity=0)
        call_command("loaddata", "emailtemplate.json", verbosity=0)

        self.assertEqual(
            list(
                EmailTemplate.objects.filter(pk__in=[161, 162, 170])
                .order_by("pk")
                .values()
            ),
            existing,
        )
        self.assertEqual(
            EmailTemplate.objects.filter(template_name="merged").count(), 2
        )

    def test_reloading_fixture_after_upgrade_keeps_one_template_per_role_and_locale(
        self,
    ):
        self.legacy_upgrade()

        call_command("loaddata", "emailtemplate.json", verbosity=0)
        call_command("loaddata", "emailtemplate.json", verbosity=0)

        self.assertEqual(
            EmailTemplate.objects.filter(template_name__startswith="reopened_").count(),
            33,
        )
        for locale in (
            "en",
            "cs",
            "de",
            "es",
            "fi",
            "fr",
            "it",
            "pl",
            "ru",
            "zh",
            None,
        ):
            for role in ("submitter", "owner", "cc"):
                with self.subTest(locale=locale, role=role):
                    self.assertIsNotNone(
                        EmailTemplate.objects.get(
                            template_name=f"reopened_{role}", locale=locale
                        ).pk
                    )

    def test_upgrade_and_fixture_create_the_same_reopened_templates(self):
        def reopened():
            return list(
                EmailTemplate.objects.filter(template_name__startswith="reopened_")
                .order_by("template_name", "locale")
                .values_list(
                    "template_name",
                    "locale",
                    "subject",
                    "heading",
                    "plain_text",
                    "html",
                )
            )

        self.legacy_upgrade()
        upgraded = reopened()
        EmailTemplate.objects.all().delete()
        call_command("loaddata", "emailtemplate.json", verbosity=0)

        self.assertEqual(upgraded, reopened())

    def test_fixture_reuses_matching_template_at_a_different_primary_key(self):
        template = EmailTemplate.objects.create(
            pk=9000,
            template_name="updated_submitter",
            locale="en",
            subject="Old default subject",
            heading="Old heading",
            plain_text="Old body",
            html="<p>Old body</p>",
        )

        call_command("loaddata", "emailtemplate.json", verbosity=0)

        self.assertEqual(
            EmailTemplate.objects.get(
                template_name="updated_submitter", locale="en"
            ).pk,
            template.pk,
        )
        template.refresh_from_db()
        self.assertEqual(template.subject, "(Updated)")

    def test_fixture_initializes_reopened_templates_on_an_empty_database(self):
        call_command("loaddata", "emailtemplate.json", verbosity=0)

        self.assertEqual(
            EmailTemplate.objects.filter(template_name__startswith="reopened_").count(),
            33,
        )
        self.assertEqual(EmailTemplate.objects.count(), 193)
