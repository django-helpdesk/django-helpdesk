from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from playwright.sync_api import expect, sync_playwright

from helpdesk.models import Queue, Ticket

MARKUP = '<b id="injected">x</b>'


@override_settings(LANGUAGE_CODE="en-us")
class MyTicketsEscapingTests(StaticLiveServerTestCase):
    def test_my_tickets_shows_ticket_data_as_text(self):
        password = "customer-test-password"
        email = "o'brien+help&desk@example.com"
        customer = get_user_model().objects.create_user(
            username="customer", email=email, password=password
        )
        queue = Queue.objects.create(
            title=f"Support {MARKUP}", slug="support", allow_public_submission=True
        )
        ticket = Ticket.objects.create(
            queue=queue, title=f"Printer jam {MARKUP}", submitter_email=email
        )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_context(locale="en-US").new_page()
                page.goto(self.live_server_url + "/login/?next=/tickets/my-tickets/")
                page.get_by_label("Username", exact=True).fill(customer.username)
                page.get_by_label("Password", exact=True).fill(password)
                page.get_by_role("button", name="Log in", exact=True).click()

                row = page.locator("#ticketsTable tbody tr", has_text="Printer jam")
                expect(row).to_contain_text(ticket.title)
                expect(row).to_contain_text(queue.title)
                expect(page.locator("#injected")).to_have_count(0)

                row.get_by_role("link").click()
                expect(page.locator("body")).to_contain_text(ticket.title)
                self.assertIn("/view/", page.url)
            finally:
                browser.close()
