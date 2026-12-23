from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from helpdesk.models import EmailTemplate


def template_values(**kwargs):
    return {
        "template_name": "custom_notice",
        "locale": "en",
        "subject": "Subject",
        "heading": "Heading",
        "plain_text": "Body",
        "html": "<p>Body</p>",
        **kwargs,
    }


class EmailTemplateConstraintTests(TestCase):
    def test_duplicate_natural_keys_are_rejected(self):
        for original, duplicate in (("en", "en"), (None, None), (None, "")):
            with self.subTest(original=original, duplicate=duplicate):
                EmailTemplate.objects.filter(template_name="custom_notice").delete()
                EmailTemplate.objects.create(**template_values(locale=original))
                values = template_values(
                    template_name="Custom_Notice", locale=duplicate
                )

                with self.assertRaisesMessage(ValidationError, "already exists"):
                    EmailTemplate(**values).full_clean()
                with self.assertRaises(IntegrityError), transaction.atomic():
                    EmailTemplate.objects.create(**values)

    def test_same_name_is_allowed_in_different_locales(self):
        for locale in ("en", "fr", None):
            template = EmailTemplate(**template_values(locale=locale))
            template.full_clean()
            template.save()

        self.assertEqual(
            EmailTemplate.objects.get_by_natural_key("CUSTOM_NOTICE", None).locale,
            None,
        )


BEFORE = [("helpdesk", "0044_kbcategory_description_optional")]
AFTER = [("helpdesk", "0045_reopened_email_templates")]


class EmailTemplateConstraintMigrationTests(TransactionTestCase):
    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps.get_model(
            "helpdesk", "EmailTemplate"
        )

    def test_upgrade_renames_existing_duplicates_and_keeps_their_contents(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes("helpdesk")
        self.addCleanup(self.migrate, latest)
        OldTemplate = self.migrate(BEFORE)
        OldTemplate.objects.all().delete()
        rows = {}
        for key, name, locale in (
            ("kept", "custom_notice", "en"),
            ("duplicate", "Custom_Notice", "en"),
            ("other_locale", "custom_notice", "fr"),
            ("blank", "custom_notice", ""),
            ("fallback", "custom_notice", None),
            ("long", "x" * 100, "en"),
            ("long_duplicate", "x" * 100, "en"),
            ("only_blank", "blank_notice", ""),
        ):
            rows[key] = OldTemplate.objects.create(
                **template_values(template_name=name, locale=locale, subject=key)
            ).pk

        NewTemplate = self.migrate(AFTER)

        for key, name, locale in (
            ("kept", "custom_notice", "en"),
            ("duplicate", f"Custom_Notice (duplicate {rows['duplicate']})", "en"),
            ("other_locale", "custom_notice", "fr"),
            ("blank", f"custom_notice (duplicate {rows['blank']})", None),
            ("fallback", "custom_notice", None),
            ("long", "x" * 100, "en"),
            ("only_blank", "blank_notice", None),
        ):
            with self.subTest(key=key):
                template = NewTemplate.objects.get(pk=rows[key])
                self.assertEqual(template.template_name, name)
                self.assertEqual(template.locale, locale)
                self.assertEqual(template.subject, key)
        long_name = NewTemplate.objects.get(pk=rows["long_duplicate"]).template_name
        self.assertEqual(len(long_name), 100)
        self.assertTrue(long_name.endswith(f" (duplicate {rows['long_duplicate']})"))
        self.assertEqual(
            NewTemplate.objects.filter(template_name__startswith="reopened_").count(),
            33,
        )
