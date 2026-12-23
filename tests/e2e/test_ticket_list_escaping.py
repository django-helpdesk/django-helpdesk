from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from playwright.sync_api import expect, sync_playwright

from helpdesk.models import Queue, Ticket

MARKUP = '<b id="injected">x</b>'


@override_settings(LANGUAGE_CODE="en-us")
class TicketListEscapingTests(StaticLiveServerTestCase):
    def test_ticket_list_shows_user_data_as_text(self):
        password = "staff-test-password"
        staff = get_user_model().objects.create_user(
            username="support-agent",
            email="agent@example.com",
            password=password,
            is_staff=True,
            is_superuser=True,
        )
        assignee = get_user_model().objects.create_user(
            username="restricted-agent",
            first_name=MARKUP,
            is_staff=True,
        )
        queue = Queue.objects.create(title=f"Support {MARKUP}", slug="support")
        Ticket.objects.create(
            queue=queue,
            title="Printer jam",
            submitter_email=f'"{MARKUP}"@example.com',
            assigned_to=assignee,
        )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_context(locale="en-US").new_page()
                page.goto(self.live_server_url + "/login/?next=/tickets/")
                page.get_by_label("Username", exact=True).fill(staff.username)
                page.get_by_label("Password", exact=True).fill(password)
                page.get_by_role("button", name="Log in", exact=True).click()

                row = page.locator("#ticketTable tbody tr", has_text="Printer jam")
                expect(row).to_contain_text(f'"{MARKUP}"@example.com')
                expect(row).to_contain_text(MARKUP)
                expect(page.locator("#injected")).to_have_count(0)
            finally:
                browser.close()
