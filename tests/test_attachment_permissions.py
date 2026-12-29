"""Who may add, change or delete the attachments of a follow-up."""

import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from helpdesk.models import FollowUp, FollowUpAttachment, Queue, Ticket

API_URL = "/api/followups-attachments/"


class AttachmentPermissionTests(TestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        media_settings = override_settings(MEDIA_ROOT=media.name)
        media_settings.enable()
        self.addCleanup(media_settings.disable)

        User = get_user_model()
        self.author = User.objects.create(username="author", is_staff=True)
        self.colleague = User.objects.create(username="colleague", is_staff=True)
        self.superuser = User.objects.create(
            username="root", is_staff=True, is_superuser=True
        )
        queue = Queue.objects.create(title="Queue", slug="queue")
        self.ticket = Ticket.objects.create(title="Ticket", queue=queue)
        self.followup = self.create_followup(self.author)
        self.attachment = self.create_attachment(self.followup)

    def create_followup(self, user):
        return FollowUp.objects.create(ticket=self.ticket, title="Note", user=user)

    def create_attachment(self, followup):
        return FollowUpAttachment.objects.create(
            followup=followup,
            file=SimpleUploadedFile("a.txt", b"original", content_type="text/plain"),
            filename="a.txt",
            mime_type="text/plain",
            size=8,
        )

    def api_url(self, attachment):
        return f"{API_URL}{attachment.pk}/"

    def delete_url(self, attachment):
        return reverse("helpdesk:attachment_del", args=[self.ticket.pk, attachment.pk])

    def patch(self, attachment, **data):
        return self.client.patch(
            self.api_url(attachment), data, content_type="application/json"
        )

    def upload(self, followup):
        return self.client.post(
            API_URL,
            {
                "followup": followup.pk,
                "file": SimpleUploadedFile("b.txt", b"new", content_type="text/plain"),
                "filename": "b.txt",
                "mime_type": "text/plain",
                "size": 3,
            },
        )

    def exists(self, attachment):
        return FollowUpAttachment.objects.filter(pk=attachment.pk).exists()

    def test_colleague_can_read_but_not_change_an_attachment(self):
        self.client.force_login(self.colleague)

        self.assertEqual(
            self.client.get(self.api_url(self.attachment)).status_code, 200
        )
        self.assertEqual(
            self.patch(self.attachment, filename="evil.txt").status_code, 403
        )
        self.assertEqual(
            self.client.delete(self.api_url(self.attachment)).status_code, 403
        )

        self.attachment.refresh_from_db()
        self.assertEqual(self.attachment.filename, "a.txt")

    def test_colleague_cannot_delete_an_attachment_from_the_ticket_page(self):
        self.client.force_login(self.colleague)
        url = self.delete_url(self.attachment)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(self.exists(self.attachment))

    def test_colleague_cannot_add_an_attachment_to_the_follow_up(self):
        self.client.force_login(self.colleague)
        response = self.upload(self.followup)
        self.assertEqual(response.status_code, 400)
        self.assertIn("followup", response.json())
        self.assertEqual(self.followup.followupattachment_set.count(), 1)

    def test_attachment_cannot_be_moved_onto_the_follow_up_of_another_user(self):
        own = self.create_attachment(self.create_followup(self.colleague))
        self.client.force_login(self.colleague)
        response = self.patch(own, followup=self.followup.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("followup", response.json())
        own.refresh_from_db()
        self.assertEqual(own.followup.user, self.colleague)

    def test_only_superusers_change_attachments_of_a_follow_up_without_author(self):
        attachment = self.create_attachment(self.create_followup(None))

        self.client.force_login(self.colleague)
        self.assertEqual(self.patch(attachment, filename="x.txt").status_code, 403)
        self.assertEqual(self.client.post(self.delete_url(attachment)).status_code, 403)
        self.assertTrue(self.exists(attachment))

        self.client.force_login(self.superuser)
        self.assertEqual(self.client.post(self.delete_url(attachment)).status_code, 302)
        self.assertFalse(self.exists(attachment))

    def test_author_and_superuser_can_add_change_and_delete(self):
        for user in (self.author, self.superuser):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.upload(self.followup)
                self.assertEqual(response.status_code, 201, response.content)
                attachment = FollowUpAttachment.objects.get(pk=response.json()["id"])
                self.assertEqual(
                    self.patch(attachment, filename="c.txt").status_code, 200
                )
                self.assertEqual(
                    self.client.delete(self.api_url(attachment)).status_code, 204
                )

                attachment = self.create_attachment(self.followup)
                response = self.client.post(self.delete_url(attachment))
                self.assertEqual(response.status_code, 302)
                self.assertFalse(self.exists(attachment))

    def test_ticket_page_offers_deletion_to_those_allowed(self):
        orphan = self.create_attachment(self.create_followup(None))
        page = reverse("helpdesk:view", args=[self.ticket.pk])
        # Users who may delete the attachment of the author, then the one of a
        # follow-up without author. Each is listed in the ticket details and in
        # the follow-ups.
        cases = [
            (self.author, 2, 0),
            (self.colleague, 0, 0),
            (self.superuser, 2, 2),
        ]
        for user, own_links, orphan_links in cases:
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(page)
                self.assertContains(
                    response, self.delete_url(self.attachment), own_links
                )
                self.assertContains(response, self.delete_url(orphan), orphan_links)
