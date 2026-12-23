from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from helpdesk.models import KBCategory


class KBCategoryModelTests(TestCase):
    """
    Test suite for the KB Category model.
    """

    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="testpass"
        )
        cls.kb_category = KBCategory.objects.create(
            name="Accounts",
            title="Customer Accounts",
            slug="customer-accounts",
            description="Account access related problems",
        )

    def setUp(self):
        self.request = RequestFactory().get("/admin/")
        self.request.user = self.admin_user

    def test_str_representation(self):
        self.assertEqual(str(self.kb_category), self.kb_category.name)

    def test_absolute_url(self):
        actual = self.kb_category.get_absolute_url()
        expected = reverse(
            "helpdesk:kb_category", kwargs={"slug": self.kb_category.slug}
        )
        self.assertEqual(actual, expected)

    def test_verbose_names(self):
        meta = self.kb_category._meta
        self.assertEqual(meta.verbose_name, "Knowledge base category")
        self.assertEqual(meta.verbose_name_plural, "Knowledge base categories")

    def test_category_without_description_passes_model_validation(self):
        category = KBCategory(
            name="Billing", title="Billing", slug="billing", description=""
        )

        category.full_clean()
        category.save()
        category.refresh_from_db()

        self.assertEqual(category.description, "")

    def test_admin_form_can_create_and_edit_without_description(self):
        form_class = admin.site._registry[KBCategory].get_form(self.request)
        data = {
            "name": "Billing",
            "title": "Billing",
            "slug": "billing",
            "description": "",
            "public": True,
        }
        form = form_class(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        category = form.save()

        category.description = "Existing billing information"
        category.save()
        form = form_class(data=data, instance=category)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        category.refresh_from_db()

        self.assertEqual(category.description, "")

    def test_admin_form_preserves_description(self):
        form_class = admin.site._registry[KBCategory].get_form(self.request)
        form = form_class(
            data={
                "name": self.kb_category.name,
                "title": self.kb_category.title,
                "slug": self.kb_category.slug,
                "description": self.kb_category.description,
                "public": True,
            },
            instance=self.kb_category,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().description, self.kb_category.description)
