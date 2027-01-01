"""
django-helpdesk - A Django powered ticket tracker for small enterprise.

(c) Copyright 2008 Jutda. All Rights Reserved. See LICENSE for details.

models.py - Model (and hence database) definitions. This is the core of the
            helpdesk structure.
"""

from __future__ import annotations

import datetime
import mimetypes
import os
import re
import uuid
from io import StringIO
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.db.models import QuerySet, Value
from django.db.models.functions import Coalesce, Lower
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.html import linebreaks
from django.utils.safestring import SafeString, mark_safe
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from markdown import markdown
from markdown.extensions import Extension
from rest_framework import serializers

from helpdesk import settings as helpdesk_settings

from .lib import (
    build_base_url,
    convert_value,
    daily_time_spent_calculation,
    format_time_spent,
)
from .sanitize import sanitize_markdown_html
from .templated_email import send_templated_mail
from .validators import validate_file_extension

User = get_user_model()


class EscapeHtml(Extension):
    def extendMarkdown(self, md):
        md.preprocessors.deregister("html_block")
        md.inlinePatterns.deregister("html")


# Rendering markdown takes quadratic time on some inputs, so a text over these
# limits is shown as plain text. The cost is a number of markers multiplied by
# the length of the text they are searched in.
MARKDOWN_MAX_LENGTH = 100_000
MARKDOWN_MAX_COST = 2_000_000


def markdown_is_too_expensive(text):
    if len(text) > MARKDOWN_MAX_LENGTH:
        return True

    lines = text.splitlines()
    # Fences are matched against the whole text.
    fences = sum(line.lstrip().startswith(("```", "~~~")) for line in lines)
    cost = fences * len(text)
    # Inline markers are matched within their paragraph. A line break is also
    # one, about a hundred times cheaper than the others.
    length = markers = 0
    for line in [*lines, ""]:
        if line.strip():
            length += len(line) + 1
            markers += 0.01 + sum(line.count(marker) for marker in "[`\\")
        else:
            cost += markers * length
            length = markers = 0
    return cost > MARKDOWN_MAX_COST


def get_markdown(text):
    """
    Render markdown to safe HTML. Raw HTML is escaped, and links and images keep
    their URL only if it is relative or uses one of ALLOWED_URL_SCHEMES.

    A text that would take too long to render is returned as escaped plain text.
    """
    if not text:
        return ""

    if markdown_is_too_expensive(text):
        return linebreaks(text, autoescape=True)

    rendered = markdown(
        text,
        extensions=[
            EscapeHtml(),
            "markdown.extensions.nl2br",
            "markdown.extensions.fenced_code",
        ],
    )
    return mark_safe(sanitize_markdown_html(rendered))


class Queue(models.Model):
    """
    A queue is a collection of tickets into what would generally be business
    areas or departments.

    For example, a company may have a queue for each Product they provide, or
    a queue for each of Accounts, Pre-Sales, and Support.

    """

    title = models.CharField(
        _("Title"),
        max_length=100,
    )

    slug = models.SlugField(
        _("Slug"),
        max_length=50,
        unique=True,
        help_text=_(
            "This slug is used when building ticket ID's. Once set, "
            "try not to change it or e-mailing may get messy."
        ),
    )

    email_address = models.EmailField(
        _("E-Mail Address"),
        blank=True,
        null=True,
        help_text=_(
            "All outgoing e-mails for this queue will use this e-mail "
            "address. If you use IMAP or POP3, this should be the e-mail "
            "address for that mailbox."
        ),
    )

    locale = models.CharField(
        _("Locale"),
        max_length=10,
        blank=True,
        null=True,
        help_text=_(
            "Locale of this queue. All correspondence in this "
            "queue will be in this language."
        ),
    )

    allow_public_submission = models.BooleanField(
        _("Allow Public Submission?"),
        blank=True,
        default=False,
        help_text=_("Should this queue be listed on the public submission form?"),
    )

    allow_email_submission = models.BooleanField(
        _("Allow E-Mail Submission?"),
        blank=True,
        default=False,
        help_text=_("Do you want to poll the e-mail box below for new tickets?"),
    )

    escalate_days = models.IntegerField(
        _("Escalation Days"),
        blank=True,
        null=True,
        help_text=_(
            "For tickets which are not held, how often do you wish to "
            "increase their priority? Set to 0 for no escalation."
        ),
    )

    new_ticket_cc = models.CharField(
        _("New Ticket CC Address"),
        blank=True,
        null=True,
        max_length=200,
        help_text=_(
            "If an e-mail address is entered here, then it will "
            "receive notification of all new tickets created for this queue. "
            "Enter a comma between multiple e-mail addresses."
        ),
    )

    updated_ticket_cc = models.CharField(
        _("Updated Ticket CC Address"),
        blank=True,
        null=True,
        max_length=200,
        help_text=_(
            "If an e-mail address is entered here, then it will "
            "receive notification of all activity (new tickets, closed "
            "tickets, updates, reassignments, etc) for this queue. Separate "
            "multiple addresses with a comma."
        ),
    )

    enable_notifications_on_email_events = models.BooleanField(
        _("Notify contacts when email updates arrive"),
        blank=True,
        default=False,
        help_text=_(
            "When an email arrives to either create a ticket or to "
            "interact with an existing discussion. Should email notifications be sent ? "
            "Note: the new_ticket_cc and updated_ticket_cc work independently of this feature"
        ),
    )

    email_box_type = models.CharField(
        _("E-Mail Box Type"),
        max_length=5,
        choices=(
            ("pop3", _("POP 3")),
            ("imap", _("IMAP")),
            ("oauth", _("IMAP OAUTH")),
            ("local", _("Local Directory")),
        ),
        blank=True,
        null=True,
        help_text=_(
            "E-Mail server type for creating tickets automatically "
            "from a mailbox - both POP3 and IMAP are supported, as well as "
            "reading from a local directory."
        ),
    )

    email_box_host = models.CharField(
        _("E-Mail Hostname"),
        max_length=200,
        blank=True,
        null=True,
        help_text=_(
            "Your e-mail server address - either the domain name or "
            'IP address. May be "localhost".'
        ),
    )

    email_box_port = models.IntegerField(
        _("E-Mail Port"),
        blank=True,
        null=True,
        help_text=_(
            "Port number to use for accessing e-mail. Default for "
            'POP3 is "110", and for IMAP is "143". This may differ on some '
            "servers. Leave it blank to use the defaults."
        ),
    )

    email_box_ssl = models.BooleanField(
        _("Use SSL for E-Mail?"),
        blank=True,
        default=False,
        help_text=_(
            "Whether to use SSL for IMAP or POP3 - the default ports "
            "when using SSL are 993 for IMAP and 995 for POP3."
        ),
    )

    email_box_user = models.CharField(
        _("E-Mail Username"),
        max_length=200,
        blank=True,
        null=True,
        help_text=_("Username for accessing this mailbox."),
    )

    email_box_pass = models.CharField(
        _("E-Mail Password"),
        max_length=200,
        blank=True,
        null=True,
        help_text=_("Password for the above username"),
    )

    email_box_imap_folder = models.CharField(
        _("IMAP Folder"),
        max_length=100,
        blank=True,
        null=True,
        help_text=_(
            "If using IMAP, what folder do you wish to fetch messages "
            "from? This allows you to use one IMAP account for multiple "
            "queues, by filtering messages on your IMAP server into separate "
            "folders. Default: INBOX."
        ),
    )

    email_box_local_dir = models.CharField(
        _("E-Mail Local Directory"),
        max_length=200,
        blank=True,
        null=True,
        help_text=_(
            "If using a local directory, what directory path do you "
            "wish to poll for new email? "
            "Example: /var/lib/mail/helpdesk/"
        ),
    )

    permission_name = models.CharField(
        _("Django auth permission name"),
        max_length=72,  # based on prepare_permission_name() prepending chars to slug
        blank=True,
        null=True,
        editable=False,
        help_text=_("Name used in the django.contrib.auth permission system"),
    )

    email_box_interval = models.IntegerField(
        _("E-Mail Check Interval"),
        help_text=_("How often do you wish to check this mailbox? (in Minutes)"),
        blank=True,
        null=True,
        default="5",
    )

    email_box_last_check = models.DateTimeField(
        blank=True,
        null=True,
        editable=False,
        # This is updated by management/commands/get_mail.py.
    )

    socks_proxy_type = models.CharField(
        _("Socks Proxy Type"),
        max_length=8,
        choices=(("socks4", _("SOCKS4")), ("socks5", _("SOCKS5"))),
        blank=True,
        null=True,
        help_text=_(
            "SOCKS4 or SOCKS5 allows you to proxy your connections through a SOCKS server."
        ),
    )

    socks_proxy_host = models.GenericIPAddressField(
        _("Socks Proxy Host"),
        blank=True,
        null=True,
        help_text=_("Socks proxy IP address. Default: 127.0.0.1"),
    )

    socks_proxy_port = models.IntegerField(
        _("Socks Proxy Port"),
        blank=True,
        null=True,
        help_text=_("Socks proxy port number. Default: 9150 (default TOR port)"),
    )

    logging_type = models.CharField(
        _("Logging Type"),
        max_length=5,
        choices=(
            ("none", _("None")),
            ("debug", _("Debug")),
            ("info", _("Information")),
            ("warn", _("Warning")),
            ("error", _("Error")),
            ("crit", _("Critical")),
        ),
        blank=True,
        null=True,
        help_text=_(
            "Set the default logging level. All messages at that "
            "level or above will be logged to the directory set "
            "below. If no level is set, logging will be disabled."
        ),
    )

    logging_dir = models.CharField(
        _("Logging Directory"),
        max_length=200,
        blank=True,
        null=True,
        help_text=_(
            "If logging is enabled, what directory should we use to "
            "store log files for this queue? "
            "The standard logging mechanisms are used if no directory is set"
        ),
    )

    default_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="default_owner",
        blank=True,
        null=True,
        verbose_name=_("Default owner"),
    )

    dedicated_time = models.DurationField(
        help_text=_("Time to be spent on this Queue in total"), blank=True, null=True
    )

    def __str__(self):
        return f"{self.title}"

    class Meta:
        ordering = ("title",)
        verbose_name = _("Queue")
        verbose_name_plural = _("Queues")

    def _from_address(self):
        """
        Short property to provide a sender address in SMTP format,
        eg 'Name <email>'. We do this so we can put a simple error message
        in the sender name field, so hopefully the admin can see and fix it.
        """
        if not self.email_address:
            # must check if given in format "Foo <foo@example.com>"
            default_email = re.match(
                ".*<(?P<email>.*@*.)>", settings.DEFAULT_FROM_EMAIL
            )
            if default_email is not None:
                # already in the right format, so just include it here
                return f"NO QUEUE EMAIL ADDRESS DEFINED {settings.DEFAULT_FROM_EMAIL}"
            else:
                return f"NO QUEUE EMAIL ADDRESS DEFINED <{settings.DEFAULT_FROM_EMAIL}>"
        else:
            return f"{self.title} <{self.email_address}>"

    from_address = property(_from_address)

    @property
    def time_spent(self):
        """Return back total time spent on the ticket. This is calculated value
        based on total sum from all FollowUps
        """
        res = FollowUp.objects.filter(ticket__queue=self).aggregate(
            models.Sum("time_spent")
        )
        return res.get("time_spent__sum", datetime.timedelta(0))

    @property
    def time_spent_formated(self):
        return format_time_spent(self.time_spent)

    def prepare_permission_name(self):
        """Prepare internally the codename for the permission and store it in permission_name.
        :return: The codename that can be used to create a new Permission object.
        """
        # Prepare the permission associated to this Queue
        basename = f"queue_access_{self.slug}"
        self.permission_name = f"helpdesk.{basename}"
        return basename

    def save(self, *args, **kwargs):
        if self.email_box_type == "imap" and not self.email_box_imap_folder:
            self.email_box_imap_folder = "INBOX"

        if self.socks_proxy_type:
            if not self.socks_proxy_host:
                self.socks_proxy_host = "127.0.0.1"
            if not self.socks_proxy_port:
                self.socks_proxy_port = 9150
        else:
            self.socks_proxy_host = None
            self.socks_proxy_port = None

        if not self.email_box_port:
            if self.email_box_type == "imap" and self.email_box_ssl:
                self.email_box_port = 993
            elif self.email_box_type == "imap" and not self.email_box_ssl:
                self.email_box_port = 143
            elif self.email_box_type == "pop3" and self.email_box_ssl:
                self.email_box_port = 995
            elif self.email_box_type == "pop3" and not self.email_box_ssl:
                self.email_box_port = 110

        if not self.id:
            # Prepare the permission codename and the permission
            # (even if they are not needed with the current configuration)
            basename = self.prepare_permission_name()

            Permission.objects.create(
                name=_("Permission for queue: ") + self.title,
                content_type=ContentType.objects.get_for_model(self.__class__),
                codename=basename,
            )

        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        permission_name = self.permission_name
        super().delete(*args, **kwargs)

        # once the Queue is safely deleted, remove the permission (if exists)
        if permission_name:
            try:
                p = Permission.objects.get(codename=permission_name[9:])
                p.delete()
            except ObjectDoesNotExist:
                pass


def mk_secret():
    return str(uuid.uuid4())


class Ticket(models.Model):
    """
    To allow a ticket to be entered as quickly as possible, only the
    bare minimum fields are required. These basically allow us to
    sort and manage the ticket. The user can always go back and
    enter more information later.

    A good example of this is when a customer is on the phone, and
    you want to give them a ticket ID as quickly as possible. You can
    enter some basic info, save the ticket, give the customer the ID
    and get off the phone, then add in further detail at a later time
    (once the customer is not on the line).

    Note that assigned_to is optional - unassigned tickets are displayed on
    the dashboard to prompt users to take ownership of them.
    """

    OPEN_STATUS = helpdesk_settings.OPEN_STATUS
    REOPENED_STATUS = helpdesk_settings.REOPENED_STATUS
    RESOLVED_STATUS = helpdesk_settings.RESOLVED_STATUS
    CLOSED_STATUS = helpdesk_settings.CLOSED_STATUS
    DUPLICATE_STATUS = helpdesk_settings.DUPLICATE_STATUS

    STATUS_CHOICES = helpdesk_settings.TICKET_STATUS_CHOICES
    OPEN_STATUSES = helpdesk_settings.TICKET_OPEN_STATUSES
    STATUS_CHOICES_FLOW = helpdesk_settings.TICKET_STATUS_CHOICES_FLOW
    STATUS_CSS_CLASSES = helpdesk_settings.TICKET_STATUS_CSS_CLASSES

    PRIORITY_CHOICES = helpdesk_settings.TICKET_PRIORITY_CHOICES
    PRIORITY_CSS_CLASSES = helpdesk_settings.TICKET_PRIORITY_CSS_CLASSES

    title = models.CharField(_("Title"), max_length=200)

    queue = models.ForeignKey(Queue, on_delete=models.CASCADE, verbose_name=_("Queue"))

    created = models.DateTimeField(
        _("Created"),
        blank=True,
        help_text=_("Date this ticket was first created"),
        auto_now_add=True,
    )

    modified = models.DateTimeField(
        _("Modified"),
        blank=True,
        help_text=_("Date this ticket was most recently changed."),
        auto_now=True,
    )

    submitter_email = models.EmailField(
        _("Submitter E-Mail"),
        blank=True,
        null=True,
        help_text=_(
            "The submitter will receive an email for all public "
            "follow-ups left for this task."
        ),
    )

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="assigned_to",
        blank=True,
        null=True,
        verbose_name=_("Assigned to"),
    )

    status = models.IntegerField(
        _("Status"), choices=STATUS_CHOICES, default=OPEN_STATUS
    )

    on_hold = models.BooleanField(
        _("On Hold"),
        blank=True,
        default=False,
        help_text=_("If a ticket is on hold, it will not automatically be escalated."),
    )

    description = models.TextField(
        _("Description"),
        blank=True,
        null=True,
        help_text=_("The content of the customers query."),
    )

    resolution = models.TextField(
        _("Resolution"),
        blank=True,
        null=True,
        help_text=_("The resolution provided to the customer by our staff."),
    )

    priority = models.IntegerField(
        _("Priority"),
        choices=PRIORITY_CHOICES,
        default=3,
        blank=3,
        help_text=_("1 = Highest Priority, 5 = Low Priority"),
    )

    due_date = models.DateTimeField(
        _("Due on"),
        blank=True,
        null=True,
    )

    last_escalation = models.DateTimeField(
        blank=True,
        null=True,
        editable=False,
        help_text=_(
            "The date this ticket was last escalated - updated "
            "automatically by management/commands/escalate_tickets.py."
        ),
    )

    secret_key = models.CharField(
        _("Secret key needed for viewing/editing ticket by non-logged in users"),
        max_length=36,
        default=mk_secret,
    )

    kbitem = models.ForeignKey(
        "KBItem",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        verbose_name=_(
            "Knowledge base item the user was viewing when they created this ticket."
        ),
    )

    merged_to = models.ForeignKey(
        "self",
        verbose_name=_("merged to"),
        related_name="merged_tickets",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        get_latest_by = "created"
        ordering = ("id",)
        verbose_name = _("Ticket")
        verbose_name_plural = _("Tickets")

    def __str__(self) -> str:
        return f"{self.id} {self.title}"

    def get_absolute_url(self) -> str:
        return reverse_lazy("helpdesk:view", args=(self.id,))

    def save(self, *args, **kwargs) -> None:
        if len(self.title) > 200:
            self.title = self.title[:197] + "..."

        super().save(*args, **kwargs)

    @property
    def time_spent(self):
        """Return back total time spent on the ticket. This is calculated value
        based on total sum from all FollowUps
        """
        res = FollowUp.objects.filter(ticket=self).aggregate(models.Sum("time_spent"))
        return res.get("time_spent__sum", datetime.timedelta(0))

    @property
    def time_spent_formated(self):
        return format_time_spent(self.time_spent)

    def send(self, roles, dont_send_to=None, sent_to=None, **kwargs):
        """
        Send notifications to everyone interested in this ticket.

        The roles argument is a dictionary mapping from roles to (template, context) pairs.
        If a role is not present in the dictionary, users of that type will not receive the notification.

        The following roles exist:

          - 'submitter'
          - 'new_ticket_cc'
          - 'ticket_cc'
          - 'assigned_to'

        Here is an example roles dictionary:

        {
            'submitter': (template_name, context),
            'assigned_to': (template_name2, context),
        }

        **kwargs are passed to send_templated_mail defined in templated_email.py

        returns the group of email addresses that won't be mailed to again, which is
        the addresses delivered to and dont_send_to and the queue address.

        """
        recipients = set()

        if dont_send_to is not None:
            recipients.update(dont_send_to)

        recipients.add(self.queue.email_address)

        def send(role, recipient):
            if recipient and recipient not in recipients and role in roles:
                template, context = roles[role]
                delivered = send_templated_mail(
                    template,
                    context,
                    recipient,
                    sender=self.queue.from_address,
                    **kwargs,
                )
                recipients.add(recipient)
                if sent_to is not None and delivered:
                    sent_to.add(recipient)

        send("submitter", self.submitter_email)
        send("ticket_cc", self.queue.updated_ticket_cc)
        send("new_ticket_cc", self.queue.new_ticket_cc)
        if self.assigned_to:
            send("assigned_to", self.assigned_to.email)
        if self.queue.enable_notifications_on_email_events:
            for cc in self.ticketcc_set.all():
                send("ticket_cc", cc.email_address)
        return recipients

    def get_notification_recipients(self, user=None):
        """
        Used to create the informational list of recipients before you send a public
        follow up
        """
        recipients = set()
        exclude = {self.queue.email_address}
        if user and user.email:
            exclude.add(user.email)

        if self.submitter_email and self.submitter_email not in exclude:
            recipients.add(self.submitter_email)

        if (
            self.assigned_to
            and self.assigned_to.email
            and self.assigned_to.email not in exclude
            and self.assigned_to.usersettings_helpdesk.email_on_ticket_change
        ):
            recipients.add(self.assigned_to.email)

        if self.queue.updated_ticket_cc and self.queue.updated_ticket_cc not in exclude:
            recipients.add(self.queue.updated_ticket_cc)

        if self.queue.enable_notifications_on_email_events:
            for cc in self.ticketcc_set.all():
                addr = cc.email_address
                if addr and addr not in exclude:
                    recipients.add(addr)

        return sorted(recipients)

    @property
    def get_assigned_to(self) -> str:
        """Show the full name or username of the staff working on this ticket
        else just say 'Unassigned'."""

        taker = self.assigned_to

        if not taker:
            return _("Unassigned")

        return taker.get_full_name() or taker.get_username()

    @property
    def ticket(self) -> str:
        """A user-friendly ticket ID, which is a combination of ticket ID
        and queue slug. This is generally used in e-mail subjects."""

        return f"[{self.ticket_for_url}]"

    @property
    def ticket_for_url(self) -> str:
        """A URL-friendly ticket ID, used in links."""
        return f"{self.queue.slug}-{self.id}"

    @property
    def get_priority_css_class(self) -> str:
        """
        Return the bootstrap class corresponding to the priority.

        Kept for backwards compatibility: feeds the row_class API field and
        several non-DataTables templates. Note these are bare badge classes
        (e.g. "success") which are inert on <tr> elements in Bootstrap 5;
        see get_priority_badge_class for the badge rendering.
        """
        CSS_MAP = {1: "danger", 2: "warning", 5: "success"}
        return CSS_MAP.get(self.priority, "")

    @property
    def get_status_badge_class(self) -> str:
        """Return the bootstrap class for the status badge, from the setting."""

        return self.STATUS_CSS_CLASSES.get(self.status, "")

    @property
    def get_priority_badge_class(self) -> str:
        """Return the bootstrap class for the priority badge, from the setting."""
        return self.PRIORITY_CSS_CLASSES.get(self.priority, "")

    @property
    def get_status(self) -> str:
        """Displays the ticket status, with an "On Hold" message if needed."""

        held_msg, dep_msg = _("On Hold"), _("Open dependencies")
        status = self.get_status_display()

        if self.on_hold:
            status = f"{status} - {held_msg}"

        if not self.can_be_resolved:
            status = f"{status} - {dep_msg}"

        return status

    def _get_allowed_status_flow(self):
        """
        Returns the list of allowed ticket status modifications for current state.
        """
        status_id_list = self.STATUS_CHOICES_FLOW.get(self.status, ())
        if status_id_list:
            # keep defined statuses in order and add labels for display
            status_dict = dict(helpdesk_settings.TICKET_STATUS_CHOICES)
            new_statuses = [
                (status_id, status_dict.get(status_id, _("No label")))
                for status_id in status_id_list
            ]
        else:
            # defaults to all choices if status was not mapped
            new_statuses = helpdesk_settings.TICKET_STATUS_CHOICES
        return new_statuses

    get_allowed_status_flow = property(_get_allowed_status_flow)

    @property
    def ticket_url(self) -> str:
        """
        Returns the relative URL of the public page for this ticket, for links
        and redirects on the site. Emails use email_url instead.
        """
        query = urlencode(
            {
                "ticket": self.ticket_for_url,
                "email": self.submitter_email,
                "key": self.secret_key,
            }
        )
        return f"{reverse('helpdesk:public_view')}?{query}"

    @property
    def email_url(self) -> str:
        """
        Returns the absolute URL of the public page for this ticket, used when
        giving a URL to the submitter of a ticket by email.
        """
        return f"{build_base_url()}{self.ticket_url}"

    @property
    def staff_url(self) -> str:
        """The absolute url of a ticket with a fully qualified domain."""

        base_url = build_base_url()
        path = self.get_absolute_url()

        return f"{base_url}{path}"

    @property
    def can_be_resolved(self) -> bool:
        """If all dependencies (if any) on a ticket are resolved then True otherwise False."""

        qs = TicketDependency.objects.filter(ticket=self)
        unresolved_deps = qs.filter(depends_on__status__in=Ticket.OPEN_STATUSES)
        return not unresolved_deps.exists()

    def get_submitter_userprofile(self) -> User | None:
        return User.objects.filter(email=self.submitter_email).first()

    @staticmethod
    def queue_and_id_from_query(query) -> tuple[str, str]:
        """
        Apply the opposite logic here compared to `ticket_for_url`
        Ensure that queues with '-' in them will work

        Ex:
            "pay-1" -> ("pay", "1")
            "1-ord-99-72 -> ("1-ord-99", "72")
        """

        *parts, ticket_id = query.split("-")
        return "-".join(parts), ticket_id

    def get_markdown(self) -> SafeString:
        return get_markdown(self.description)

    @property
    def get_resolution_markdown(self) -> SafeString:
        return get_markdown(self.resolution)

    def add_email_to_ticketcc_if_not_in(
        self,
        email: str | None = None,
        user: User | None = None,
        ticketcc: TicketCC | None = None,
    ) -> TicketCC | None:
        """
        Check that given email/user_email/ticketcc_email is not already present on the ticket
        (submitter email, assigned to, or in ticket CCs) and add it to a new ticket CC,
        or move the given one.
        """

        new_email = (
            getattr(ticketcc, "display", None) or getattr(user, "email", None) or email
        )
        if not new_email:
            raise ValueError(
                "You must provide at least one parameter to get the email from",
            )

        # Prepare all emails already into the ticket
        ticket_emails = [x.display for x in self.ticketcc_set.all()] + [
            self.submitter_email,
            getattr(self.assigned_to, "email", None),
        ]

        # Check that email is not already part of the ticket
        if new_email in ticket_emails:
            return

        if ticketcc:
            ticketcc.ticket = self
            ticketcc.save(update_fields=["ticket"])
        elif user:
            ticketcc, _ = self.ticketcc_set.get_or_create(user=user)
        else:
            ticketcc, _ = self.ticketcc_set.get_or_create(email=new_email)

        return ticketcc

    def public_custom_field_values(self):
        """Custom field values that may be shown to the submitter."""
        return self.ticketcustomfieldvalue_set.filter(
            field__staff_only=False
        ).select_related("field")

    def set_custom_field_values(self) -> None:
        for field in CustomField.objects.all():
            try:
                value = self.ticketcustomfieldvalue_set.get(field=field).value
            except TicketCustomFieldValue.DoesNotExist:
                value = None
            setattr(self, f"custom_{field.name}", value)

    def save_custom_field_values(self, data) -> None:
        for field, value in data.items():
            if field.startswith("custom_"):
                field_name = field.replace("custom_", "", 1)
                customfield = CustomField.objects.get(name=field_name)
                cfv, created = self.ticketcustomfieldvalue_set.get_or_create(
                    field=customfield, defaults={"value": convert_value(value)}
                )
                if not created:
                    cfv.value = convert_value(value)
                    cfv.save()


class FollowUpManager(models.Manager):
    def private_followups(self):
        return self.filter(public=False)

    def public_followups(self):
        return self.filter(public=True)


class FollowUp(models.Model):
    """
    A FollowUp is a comment and/or change to a ticket. We keep a simple
    title, the comment entered by the user, and the new status of a ticket
    to enable easy flagging of details on the view-ticket page.

    The title is automatically generated at save-time, based on what action
    the user took.

    Tickets that aren't public are never shown to or e-mailed to the submitter,
    although all staff can see them.
    """

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        verbose_name=_("Ticket"),
    )

    # Keep the source ID even if the merged ticket is later deleted.
    original_ticket_id = models.IntegerField(null=True, editable=False)

    date = models.DateTimeField(_("Date"), default=timezone.now)

    title = models.CharField(
        _("Title"),
        max_length=200,
        blank=True,
        null=True,
    )

    comment = models.TextField(
        _("Comment"),
        blank=True,
        null=True,
    )

    public = models.BooleanField(
        _("Public"),
        blank=True,
        default=False,
        help_text=_(
            "Public tickets are viewable by the submitter and all "
            "staff, but non-public tickets can only be seen by staff."
        ),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        verbose_name=_("User"),
    )

    new_status = models.IntegerField(
        _("New Status"),
        choices=Ticket.STATUS_CHOICES,
        blank=True,
        null=True,
        help_text=_("If the status was changed, what was it changed to?"),
    )

    message_id = models.CharField(
        _("E-Mail ID"),
        max_length=256,
        blank=True,
        null=True,
        help_text=_("The Message ID of the submitter's email."),
        editable=False,
    )

    objects = FollowUpManager()

    time_spent = models.DurationField(
        help_text=_("Time spent on this follow up"), blank=True, null=True
    )

    email_recipients = models.JSONField(
        _("E-Mail Recipients"),
        blank=True,
        null=True,
        default=None,
        help_text=_(
            "Addresses successfully notified by e-mail about this follow-up. "
            "Null means recipients were not recorded."
        ),
    )

    class Meta:
        ordering = ("date",)
        verbose_name = _("Follow-up")
        verbose_name_plural = _("Follow-ups")

    def __str__(self):
        return f"{self.title}"

    def get_absolute_url(self):
        return f"{self.ticket.get_absolute_url()}#followup{self.id}"

    def save(self, *args, **kwargs):
        self.ticket.modified = timezone.now()
        self.ticket.save()

        if helpdesk_settings.FOLLOWUP_TIME_SPENT_AUTO and not self.time_spent:
            self.time_spent = self.time_spent_calculation()

        super().save(*args, **kwargs)

    def get_markdown(self):
        return get_markdown(self.comment)

    #: A private follow-up: an internal note only staff can see.
    DIRECTION_INTERNAL = "internal"
    #: A public follow-up written by staff, so it goes out to the submitter.
    DIRECTION_OUTBOUND = "outbound"
    #: A public follow-up that came in from the submitter.
    DIRECTION_INBOUND = "inbound"

    @property
    def is_from_submitter(self):
        """Whether this follow-up was written outside the helpdesk.

        A follow-up that arrived by e-mail carries the submitter's message ID.
        Otherwise we go by the author: a non-staff user is treated as the
        submitter, and a staff user or no user at all is not. This
        misclassifies one case: the public ticket view does not currently
        record a user for anonymous submissions, so those follow-ups end up
        with no user and are indistinguishable from ones generated by the
        helpdesk itself -- reported here as not from the submitter.
        """
        from helpdesk.decorators import is_helpdesk_staff

        if self.message_id:
            return True
        if self.user is None:
            return False
        return not is_helpdesk_staff(self.user)

    @property
    def direction(self):
        """Which way this follow-up traveled, for display purposes.

        Private follow-ups stay inside the helpdesk, so they are always
        ``DIRECTION_INTERNAL`` regardless of who wrote them.
        """
        if not self.public:
            return self.DIRECTION_INTERNAL
        if self.is_from_submitter:
            return self.DIRECTION_INBOUND
        return self.DIRECTION_OUTBOUND

    @property
    def time_spent_formated(self):
        return format_time_spent(self.time_spent)

    def time_spent_calculation(self):
        "Returns timedelta according to rules settings."

        open_hours = helpdesk_settings.FOLLOWUP_TIME_SPENT_OPENING_HOURS
        holidays = helpdesk_settings.FOLLOWUP_TIME_SPENT_EXCLUDE_HOLIDAYS
        exclude_statuses = helpdesk_settings.FOLLOWUP_TIME_SPENT_EXCLUDE_STATUSES
        exclude_queues = helpdesk_settings.FOLLOWUP_TIME_SPENT_EXCLUDE_QUEUES

        # queryset for this ticket previous follow-ups
        prev_fup_qs = self.ticket.followup_set.all()
        if self.id:
            # if the follow-up exist in DB, only keep previous follow-ups
            prev_fup_qs = prev_fup_qs.filter(date__lt=self.date)

        # handle exclusions

        # extract previous status from follow-up or ticket for exclusion check
        if exclude_statuses:
            try:
                prev_fup = prev_fup_qs.latest("date")
                prev_status = prev_fup.new_status
            except ObjectDoesNotExist:
                prev_status = self.ticket.status

            # don't calculate status exclusions
            if prev_status in exclude_statuses:
                return datetime.timedelta(seconds=0)

        # find the previous queue for exclusion check
        if exclude_queues:
            try:
                prev_fup_ids = prev_fup_qs.values_list("id", flat=True)
                prev_queue_change = TicketChange.objects.filter(
                    followup_id__in=prev_fup_ids, field=_("Queue")
                ).latest("id")
                prev_queue = Queue.objects.get(pk=prev_queue_change.new_value)
                prev_queue_slug = prev_queue.slug
            except ObjectDoesNotExist:
                prev_queue_slug = self.ticket.queue.slug

            # don't calculate queue exclusions
            if prev_queue_slug in exclude_queues:
                return datetime.timedelta(seconds=0)

        # no exclusion found

        time_spent_seconds = 0

        # extract earliest from previous follow-up or ticket
        try:
            prev_fup = prev_fup_qs.latest("date")
            earliest = prev_fup.date
        except ObjectDoesNotExist:
            earliest = self.ticket.created

        # latest time is current follow-up date
        latest = self.date

        # split time interval by days
        days = latest.toordinal() - earliest.toordinal()
        for day in range(days + 1):
            if day == 0:
                start_day_time = earliest
                if days == 0:
                    # close single day case
                    end_day_time = latest
                else:
                    end_day_time = earliest.replace(
                        hour=23, minute=59, second=59, microsecond=999999
                    )
            elif day == days:
                start_day_time = latest.replace(hour=0, minute=0, second=0)
                end_day_time = latest
            else:
                middle_day_time = earliest + datetime.timedelta(days=day)
                start_day_time = middle_day_time.replace(hour=0, minute=0, second=0)
                end_day_time = middle_day_time.replace(
                    hour=23, minute=59, second=59, microsecond=999999
                )

            if start_day_time.strftime("%Y-%m-%d") not in holidays:
                time_spent_seconds += daily_time_spent_calculation(
                    start_day_time, end_day_time, open_hours
                )

        return datetime.timedelta(seconds=time_spent_seconds)


class TicketChangeQuerySet(models.QuerySet):
    def public(self):
        """Changes that may be shown to the submitter.

        Changes to a custom field are recorded under the field's name, so
        those whose field is a staff-only custom field are left out.
        """
        return self.exclude(
            field__in=CustomField.objects.filter(staff_only=True).values("name")
        )


class TicketChange(models.Model):
    """
    For each FollowUp, any changes to the parent ticket (eg Title, Priority,
    etc) are tracked here for display purposes.
    """

    followup = models.ForeignKey(
        FollowUp,
        on_delete=models.CASCADE,
        verbose_name=_("Follow-up"),
    )

    field = models.CharField(
        _("Field"),
        max_length=200,
    )

    old_value = models.TextField(
        _("Old Value"),
        blank=True,
        null=True,
    )

    new_value = models.TextField(
        _("New Value"),
        blank=True,
        null=True,
    )

    objects = TicketChangeQuerySet.as_manager()

    def __str__(self):
        out = f"{self.field} "
        if not self.new_value:
            out += gettext("removed")
        elif not self.old_value:
            out += gettext("set to %s") % self.new_value
        else:
            out += gettext('changed from "%(old_value)s" to "%(new_value)s"') % {
                "old_value": self.old_value,
                "new_value": self.new_value,
            }
        return out

    class Meta:
        verbose_name = _("Ticket change")
        verbose_name_plural = _("Ticket changes")


def attachment_path(instance, filename):
    """Just bridge"""
    return instance.attachment_path(filename)


class Attachment(models.Model):
    """
    Represents a file attached to a follow-up. This could come from an e-mail
    attachment, or it could be uploaded via the web interface.
    """

    file = models.FileField(
        _("File"),
        upload_to=attachment_path,
        max_length=1000,
        validators=[validate_file_extension],
    )

    filename = models.CharField(
        _("Filename"),
        blank=True,
        max_length=1000,
    )

    mime_type = models.CharField(
        _("MIME Type"),
        blank=True,
        max_length=255,
    )

    size = models.IntegerField(
        _("Size"),
        blank=True,
        help_text=_("Size of this file in bytes"),
    )

    def __str__(self):
        return f"{self.filename}"

    def save(self, *args, **kwargs):
        if not self.size:
            self.size = self.get_size()

        if not self.filename:
            self.filename = self.get_filename()

        if not self.mime_type:
            self.mime_type = (
                mimetypes.guess_type(self.filename, strict=False)[0]
                or "application/octet-stream"
            )

        return super().save(*args, **kwargs)

    def get_filename(self):
        return str(self.file)

    def get_size(self):
        return self.file.file.size

    def attachment_path(self, filename):
        """Provide a file path that will help prevent files being overwritten, by
        putting attachments in a folder off attachments for ticket/followup_id/.
        """
        assert NotImplementedError(
            "This method is to be implemented by Attachment classes"
        )

    class Meta:
        ordering = ("filename",)
        verbose_name = _("Attachment")
        verbose_name_plural = _("Attachments")
        abstract = True


class FollowUpAttachment(Attachment):
    followup = models.ForeignKey(
        FollowUp,
        on_delete=models.CASCADE,
        verbose_name=_("Follow-up"),
    )

    def attachment_path(self, filename):
        path = f"helpdesk/attachments/{self.followup.ticket.ticket_for_url}-{self.followup.ticket.secret_key}/{self.followup.id}"
        att_path = os.path.join(settings.MEDIA_ROOT, path)
        if (
            settings.STORAGES == "django.core.files.storage.FileSystemStorage"
            and not os.path.exists(att_path)
        ):
            os.makedirs(att_path, helpdesk_settings.HELPDESK_ATTACHMENT_DIR_PERMS)
        return os.path.join(path, filename)


class KBIAttachment(Attachment):
    kbitem = models.ForeignKey(
        "KBItem",
        on_delete=models.CASCADE,
        verbose_name=_("Knowledge base item"),
    )

    def attachment_path(self, filename):
        path = f"helpdesk/attachments/kb/{self.kbitem.category}/{self.kbitem.id}"
        att_path = os.path.join(settings.MEDIA_ROOT, path)
        if (
            settings.STORAGES == "django.core.files.storage.FileSystemStorage"
            and not os.path.exists(att_path)
        ):
            os.makedirs(att_path, helpdesk_settings.HELPDESK_ATTACHMENT_DIR_PERMS)
        return os.path.join(path, filename)


class PreSetReply(models.Model):
    """
    We can allow the admin to define a number of pre-set replies, used to
    simplify the sending of updates and resolutions. These are basically Django
    templates with a limited context - however if you wanted to get crafy it would
    be easy to write a reply that displays ALL updates in hierarchical order etc
    with use of for loops over {{ ticket.followup_set.all }} and friends.

    When replying to a ticket, the user can select any reply set for the current
    queue, and the body text is fetched via AJAX.
    """

    class Meta:
        ordering = ("name",)
        verbose_name = _("Pre-set reply")
        verbose_name_plural = _("Pre-set replies")

    queues = models.ManyToManyField(
        Queue,
        blank=True,
        help_text=_(
            "Leave blank to allow this reply to be used for all "
            "queues, or select those queues you wish to limit this reply to."
        ),
    )

    name = models.CharField(
        _("Name"),
        max_length=100,
        help_text=_(
            "Only used to assist users with selecting a reply - not shown to the user."
        ),
    )

    body = models.TextField(
        _("Body"),
        help_text=_(
            "Context available: {{ ticket }} - ticket object (eg "
            "{{ ticket.title }}); {{ queue }} - The queue; and {{ user }} "
            "- the current user."
        ),
    )

    def __str__(self):
        return f"{self.name}"


class EscalationExclusion(models.Model):
    """
    An 'EscalationExclusion' lets us define a date on which escalation should
    not happen, for example a weekend or public holiday.

    You may also have a queue that is only used on one day per week.

    To create these on a regular basis, check out the README file for an
    example cronjob that runs 'create_escalation_exclusions.py'.
    """

    queues = models.ManyToManyField(
        Queue,
        blank=True,
        help_text=_(
            "Leave blank for this exclusion to be applied to all queues, "
            "or select those queues you wish to exclude with this entry."
        ),
    )

    name = models.CharField(
        _("Name"),
        max_length=100,
    )

    date = models.DateField(
        _("Date"),
        help_text=_("Date on which escalation should not happen"),
    )

    def __str__(self):
        return f"{self.name}"

    class Meta:
        verbose_name = _("Escalation exclusion")
        verbose_name_plural = _("Escalation exclusions")


class EmailTemplateManager(models.Manager):
    def get_by_natural_key(self, template_name, locale):
        return self.get(template_name__iexact=template_name, locale=locale)


class EmailTemplate(models.Model):
    """
    Since these are more likely to be changed than other templates, we store
    them in the database.

    This means that an admin can change email templates without having to have
    access to the filesystem.
    """

    objects = EmailTemplateManager()

    template_name = models.CharField(
        _("Template Name"),
        max_length=100,
    )

    subject = models.CharField(
        _("Subject"),
        max_length=100,
        help_text=_(
            'This will be prefixed with "[ticket.ticket] ticket.title"'
            '. We recommend something simple such as "(Updated") or "(Closed)"'
            " - the same context is available as in plain_text, below."
        ),
    )

    heading = models.CharField(
        _("Heading"),
        max_length=100,
        help_text=_(
            "In HTML e-mails, this will be the heading at the top of "
            "the email - the same context is available as in plain_text, "
            "below."
        ),
    )

    plain_text = models.TextField(
        _("Plain Text"),
        help_text=_(
            "The context available to you includes {{ ticket }}, "
            "{{ queue }}, and depending on the time of the call: "
            "{{ resolution }} or {{ comment }}."
        ),
    )

    html = models.TextField(
        _("HTML"),
        help_text=_("The same context is available here as in plain_text, above."),
    )

    locale = models.CharField(
        _("Locale"),
        max_length=10,
        blank=True,
        null=True,
        help_text=_("Locale of this template."),
    )

    def __str__(self):
        return f"{self.template_name}"

    def natural_key(self):
        return self.template_name, self.locale

    class Meta:
        ordering = ("template_name", "locale")
        verbose_name = _("e-mail template")
        verbose_name_plural = _("e-mail templates")
        constraints = (
            # Lookups ignore case, and databases treat NULL locales as distinct.
            models.UniqueConstraint(
                Lower("template_name"),
                Coalesce("locale", Value("")),
                name="helpdesk_emailtemplate_natural_key",
                violation_error_message=_(
                    "An e-mail template with this name and locale already exists."
                ),
            ),
        )


class KBCategory(models.Model):
    """
    Represents a category for a group of questions and answers in the
    knowledge base.
    """

    name = models.CharField(_("Name of the category"), max_length=100)
    title = models.CharField(_("Title on knowledgebase page"), max_length=100)
    slug = models.SlugField(_("Slug"))
    description = models.TextField(_("Description"), blank=True)
    queue = models.ForeignKey(
        Queue,
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        verbose_name=_(
            "Default queue when creating a ticket after viewing this category."
        ),
    )
    public = models.BooleanField(
        default=True, verbose_name=_("Is KBCategory publicly visible?")
    )

    class Meta:
        ordering = ("title",)
        verbose_name = _("Knowledge base category")
        verbose_name_plural = _("Knowledge base categories")

    def __str__(self) -> str:
        return f"{self.name}"

    def get_absolute_url(self) -> str:
        return reverse_lazy("helpdesk:kb_category", kwargs={"slug": self.slug})


class KBItem(models.Model):
    """
    An item within the knowledgebase. Very straightforward question/answer
    style system.
    """

    voted_by = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="votes")
    downvoted_by = models.ManyToManyField(
        settings.AUTH_USER_MODEL, related_name="downvotes"
    )
    category = models.ForeignKey(
        KBCategory, on_delete=models.CASCADE, verbose_name=_("Category")
    )
    title = models.CharField(
        _("Title"),
        max_length=100,
    )
    question = models.TextField(_("Question"))
    answer = models.TextField(_("Answer"))
    votes = models.IntegerField(
        _("Votes"), help_text=_("Total number of votes cast for this item"), default=0
    )
    recommendations = models.IntegerField(
        _("Positive Votes"),
        help_text=_("Number of votes for this item which were POSITIVE."),
        default=0,
    )

    last_updated = models.DateTimeField(
        _("Last Updated"),
        help_text=_("The date on which this question was most recently changed."),
        blank=True,
    )

    team = models.ForeignKey(
        helpdesk_settings.HELPDESK_TEAMS_MODEL,
        on_delete=models.SET_NULL,
        verbose_name=_("Team"),
        blank=True,
        null=True,
    )

    order = models.PositiveIntegerField(_("Order"), blank=True, null=True)
    enabled = models.BooleanField(_("Enabled to display to users"), default=True)

    class Meta:
        ordering = ("order", "title")
        verbose_name = _("Knowledge base item")
        verbose_name_plural = _("Knowledge base items")

    def __str__(self) -> str:
        return f"{self.category.title}: {self.title}"

    def get_absolute_url(self) -> str:
        url = self.category.get_absolute_url()
        return f"{url}?kbitem={self.pk}"

    def save(self, *args, **kwargs):
        if not self.last_updated:
            self.last_updated = timezone.now()
        return super().save(*args, **kwargs)

    def get_team(self):
        return helpdesk_settings.HELPDESK_KBITEM_TEAM_GETTER(self)

    @property
    def score(self) -> int | str:
        """Return a score out of 10 or Unrated if no votes"""

        if self.votes > 0:
            return (self.recommendations / self.votes) * 10
        else:
            return _("Unrated")

    def query_url(self) -> str:
        url = reverse_lazy("helpdesk:list")
        return f"{url}?kbitem={self.pk}"

    def num_open_tickets(self) -> int:
        return Ticket.objects.filter(
            kbitem=self, status__in=Ticket.OPEN_STATUSES
        ).count()

    def unassigned_tickets(self) -> QuerySet[Ticket]:
        return Ticket.objects.filter(
            kbitem=self, status__in=Ticket.OPEN_STATUSES, assigned_to__isnull=True
        )

    def get_markdown(self) -> str:
        return get_markdown(self.answer)


class SavedSearch(models.Model):
    """
    Allow a user to save a ticket search, eg their filtering and sorting
    options, and optionally share it with other users. This lets people
    easily create a set of commonly-used filters, such as:
        * My tickets waiting on me
        * My tickets waiting on submitter
        * My tickets in 'Priority Support' queue with priority of 1
        * All tickets containing the word 'billing'.
         etc...
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        verbose_name=_("User"),
    )

    title = models.CharField(
        _("Query Name"),
        max_length=100,
        help_text=_("User-provided name for this query"),
    )

    shared = models.BooleanField(
        _("Shared With Other Users?"),
        blank=True,
        default=False,
        help_text=_("Should other users see this query?"),
    )

    query = models.TextField(
        _("Search Query"),
        help_text=_("Pickled query object. Be wary changing this."),
    )

    def __str__(self):
        if self.shared:
            return f"{self.title} (*)"
        else:
            return f"{self.title}"

    class Meta:
        verbose_name = _("Saved search")
        verbose_name_plural = _("Saved searches")


def get_default_setting(setting):
    from helpdesk.settings import DEFAULT_USER_SETTINGS

    return DEFAULT_USER_SETTINGS[setting]


def login_view_ticketlist_default():
    return get_default_setting("login_view_ticketlist")


def email_on_ticket_change_default():
    return get_default_setting("email_on_ticket_change")


def email_on_ticket_assign_default():
    return get_default_setting("email_on_ticket_assign")


def tickets_per_page_default():
    return get_default_setting("tickets_per_page")


def use_email_as_submitter_default():
    return get_default_setting("use_email_as_submitter")


def ticket_respond_layout_default():
    return get_default_setting("ticket_respond_layout")


class UserSettings(models.Model):
    """
    A bunch of user-specific settings that we want to be able to define, such
    as notification preferences and other things that should probably be
    configurable.
    """

    PAGE_SIZES = ((10, "10"), (25, "25"), (50, "50"), (100, "100"))

    RESPOND_LAYOUT_TABS = "tabs"
    RESPOND_LAYOUT_BOTTOM = "bottom"
    RESPOND_LAYOUT_TOP = "top"
    RESPOND_LAYOUTS = (
        (RESPOND_LAYOUT_TABS, _("Tabs: follow ups and respond share a tabbed card")),
        (RESPOND_LAYOUT_BOTTOM, _("Respond form below the follow ups")),
        (RESPOND_LAYOUT_TOP, _("Respond form above the follow ups")),
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="usersettings_helpdesk",
    )

    settings_pickled = models.TextField(
        _("DEPRECATED! Settings Dictionary DEPRECATED!"),
        help_text=_(
            "DEPRECATED! This is a base64-encoded representation of a pickled Python dictionary. "
            "Do not change this field via the admin."
        ),
        blank=True,
        null=True,
    )

    login_view_ticketlist = models.BooleanField(
        verbose_name=_("Show Ticket List on Login?"),
        help_text=_(
            "Display the ticket list upon login? Otherwise, the dashboard is shown."
        ),
        default=login_view_ticketlist_default,
    )

    email_on_ticket_change = models.BooleanField(
        verbose_name=_("E-mail me on ticket change?"),
        help_text=_(
            "If you're the ticket owner and the ticket is changed via the web by somebody else,"
            "do you want to receive an e-mail?"
        ),
        default=email_on_ticket_change_default,
    )

    email_on_ticket_assign = models.BooleanField(
        verbose_name=_("E-mail me when assigned a ticket?"),
        help_text=_(
            "If you are assigned a ticket via the web, do you want to receive an e-mail?"
        ),
        default=email_on_ticket_assign_default,
    )

    tickets_per_page = models.IntegerField(
        verbose_name=_("Number of tickets to show per page"),
        help_text=_("How many tickets do you want to see on the Ticket List page?"),
        default=tickets_per_page_default,
        choices=PAGE_SIZES,
    )

    use_email_as_submitter = models.BooleanField(
        verbose_name=_("Use my e-mail address when submitting tickets?"),
        help_text=_(
            "When you submit a ticket, do you want to automatically "
            "use your e-mail address as the submitter address? You "
            "can type a different e-mail address when entering the "
            "ticket if needed, this option only changes the default."
        ),
        default=use_email_as_submitter_default,
    )

    ticket_respond_layout = models.CharField(
        verbose_name=_("Ticket respond form layout"),
        help_text=_("Where should the respond form appear when viewing a ticket?"),
        max_length=16,
        choices=RESPOND_LAYOUTS,
        default=ticket_respond_layout_default,
    )

    def __str__(self):
        return f"Preferences for {self.user}"

    class Meta:
        verbose_name = _("User Setting")
        verbose_name_plural = _("User Settings")


def create_usersettings(sender, instance, created, **kwargs):
    """
    Helper function to create UserSettings instances as
    required, eg when we first create the UserSettings database
    table via 'syncdb' or when we save a new user.

    If we end up with users with no UserSettings, then we get horrible
    'DoesNotExist: UserSettings matching query does not exist.' errors.
    """
    if created:
        UserSettings.objects.create(user=instance)


models.signals.post_save.connect(create_usersettings, sender=settings.AUTH_USER_MODEL)


class IgnoreEmail(models.Model):
    """
    This model lets us easily ignore e-mails from certain senders when
    processing IMAP and POP3 mailboxes, eg mails from postmaster or from
    known trouble-makers.
    """

    class Meta:
        verbose_name = _("Ignored e-mail address")
        verbose_name_plural = _("Ignored e-mail addresses")

    queues = models.ManyToManyField(
        Queue,
        blank=True,
        help_text=_(
            "Leave blank for this e-mail to be ignored on all queues, "
            "or select those queues you wish to ignore this e-mail for."
        ),
    )

    name = models.CharField(
        _("Name"),
        max_length=100,
    )

    date = models.DateField(
        _("Date"),
        help_text=_("Date on which this e-mail address was added"),
        blank=True,
        editable=False,
    )

    email_address = models.CharField(
        _("E-Mail Address"),
        max_length=150,
        help_text=_(
            "Enter a full e-mail address, or portions with "
            "wildcards, eg *@domain.com or postmaster@*."
        ),
    )

    keep_in_mailbox = models.BooleanField(
        _("Save Emails in Mailbox?"),
        blank=True,
        default=False,
        help_text=_(
            "Do you want to save emails from this address in the mailbox? "
            "If this is unticked, emails from this address will be deleted."
        ),
    )

    def __str__(self):
        return f"{self.name}"

    def save(self, *args, **kwargs):
        if not self.date:
            self.date = timezone.now()
        return super().save(*args, **kwargs)

    def queue_list(self):
        """Return a list of the queues this IgnoreEmail applies to.
        If this IgnoreEmail applies to ALL queues, return '*'.
        """
        queues = self.queues.all().order_by("title")
        if len(queues) == 0:
            return "*"
        else:
            return ", ".join([str(q) for q in queues])

    def test(self, email):
        """
        Possible situations:
            1. Username & Domain both match
            2. Username is wildcard, domain matches
            3. Username matches, domain is wildcard
            4. username & domain are both wildcards
            5. Other (no match)

            1-4 return True, 5 returns False.
        """

        own_parts = self.email_address.split("@")
        email_parts = email.split("@")

        return bool(
            self.email_address == email
            or own_parts[0] == "*"
            and own_parts[1] == email_parts[1]
            or own_parts[1] == "*"
            and own_parts[0] == email_parts[0]
            or own_parts[0] == "*"
            and own_parts[1] == "*"
        )


class TicketCC(models.Model):
    """
    Often, there are people who wish to follow a ticket who aren't the
    person who originally submitted it. This model provides a way for those
    people to follow a ticket.

    In this circumstance, a 'person' could be either an e-mail address or
    an existing system user.
    """

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        verbose_name=_("Ticket"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        help_text=_("User who wishes to receive updates for this ticket."),
        verbose_name=_("User"),
    )

    email = models.EmailField(
        _("E-Mail Address"),
        blank=True,
        null=True,
        help_text=_("For non-user followers, enter their e-mail address"),
    )

    can_view = models.BooleanField(
        _("Can View Ticket?"),
        blank=True,
        default=False,
        help_text=_("Can this CC login to view the ticket details?"),
    )

    can_update = models.BooleanField(
        _("Can Update Ticket?"),
        blank=True,
        default=False,
        help_text=_("Can this CC login and update the ticket?"),
    )

    def _email_address(self):
        if self.user and self.user.email is not None:
            return self.user.email
        else:
            return self.email

    email_address = property(_email_address)

    def _display(self):
        if self.user:
            return self.user
        else:
            return self.email

    display = property(_display)

    def __str__(self):
        return f"{self.display} for {self.ticket.title}"

    def clean(self):
        if self.user and not self.user.email:
            raise ValidationError("User has no email address")


class CustomFieldManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().order_by("ordering")


class CustomField(models.Model):
    """
    Definitions for custom fields that are glued onto each ticket.
    """

    name = models.SlugField(
        _("Field Name"),
        help_text=_(
            "As used in the database and behind the scenes. "
            "Must be unique and consist of only lowercase letters with no punctuation."
        ),
        unique=True,
    )

    label = models.CharField(
        _("Label"),
        max_length=30,
        help_text=_("The display label for this field"),
    )

    help_text = models.TextField(
        _("Help Text"),
        help_text=_("Shown to the user when editing the ticket"),
        blank=True,
        null=True,
    )

    DATA_TYPE_CHOICES = (
        ("varchar", _("Character (single line)")),
        ("text", _("Text (multi-line)")),
        ("integer", _("Integer")),
        ("decimal", _("Decimal")),
        ("list", _("List")),
        ("boolean", _("Boolean (checkbox yes/no)")),
        ("date", _("Date")),
        ("time", _("Time")),
        ("datetime", _("Date & Time")),
        ("email", _("E-Mail Address")),
        ("url", _("URL")),
        ("ipaddress", _("IP Address")),
        ("slug", _("Slug")),
    )

    data_type = models.CharField(
        _("Data Type"),
        max_length=100,
        help_text=_("Allows you to restrict the data entered into this field"),
        choices=DATA_TYPE_CHOICES,
    )

    max_length = models.IntegerField(
        _("Maximum Length (characters)"),
        blank=True,
        null=True,
    )

    decimal_places = models.IntegerField(
        _("Decimal Places"),
        help_text=_("Only used for decimal fields"),
        blank=True,
        null=True,
    )

    empty_selection_list = models.BooleanField(
        _("Add empty first choice to List?"),
        default=False,
        help_text=_(
            "Only for List: adds an empty first entry to the choices list, "
            "which enforces that the user makes an active choice."
        ),
    )

    list_values = models.TextField(
        _("List Values"),
        help_text=_("For list fields only. Enter one option per line."),
        blank=True,
        null=True,
    )

    ordering = models.IntegerField(
        _("Ordering"),
        help_text=_(
            "Lower numbers are displayed first; higher numbers are listed later"
        ),
        blank=True,
        null=True,
    )

    def _choices_as_array(self):
        valuebuffer = StringIO(self.list_values)
        choices = [[item.strip(), item.strip()] for item in valuebuffer.readlines()]
        valuebuffer.close()
        return choices

    choices_as_array = property(_choices_as_array)

    required = models.BooleanField(
        _("Required?"),
        help_text=_("Does the user have to enter a value for this field?"),
        default=False,
    )

    staff_only = models.BooleanField(
        _("Staff Only?"),
        help_text=_(
            "If this is ticked, then the public submission form "
            "will NOT show this field"
        ),
        default=False,
    )

    objects = CustomFieldManager()

    def __str__(self):
        return f"{self.name}"

    class Meta:
        verbose_name = _("Custom field")
        verbose_name_plural = _("Custom fields")

    def get_choices(self):
        if self.data_type != "list":
            return None
        choices = self.choices_as_array
        if self.empty_selection_list:
            choices.insert(0, ("", "---------"))
        return choices

    def build_api_field(self):
        customfield_to_api_field_dict = {
            "varchar": serializers.CharField,
            "text": serializers.CharField,
            "integer": serializers.IntegerField,
            "decimal": serializers.DecimalField,
            "list": serializers.ChoiceField,
            "boolean": serializers.BooleanField,
            "date": serializers.DateField,
            "time": serializers.TimeField,
            "datetime": serializers.DateTimeField,
            "email": serializers.EmailField,
            "url": serializers.URLField,
            "ipaddress": serializers.IPAddressField,
            "slug": serializers.SlugField,
        }

        # Prepare attributes for each types
        attributes = {
            "label": self.label,
            "help_text": self.help_text,
            "required": self.required,
        }
        if self.data_type in ("varchar", "text"):
            attributes["max_length"] = self.max_length
            if self.data_type == "text":
                attributes["style"] = {"base_template": "textarea.html"}
        elif self.data_type == "decimal":
            attributes["decimal_places"] = self.decimal_places
            attributes["max_digits"] = self.max_length
        elif self.data_type == "list":
            attributes["choices"] = self.get_choices()

        try:
            return customfield_to_api_field_dict[self.data_type](**attributes)
        except KeyError:
            raise NameError(f"Unrecognized data_type {self.data_type}")


class TicketCustomFieldValue(models.Model):
    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        verbose_name=_("Ticket"),
    )

    field = models.ForeignKey(
        CustomField,
        on_delete=models.CASCADE,
        verbose_name=_("Field"),
    )

    value = models.TextField(blank=True, null=True)

    def __str__(self):
        return f"{self.ticket} / {self.field}"

    @property
    def default_value(self) -> str:
        return _("Not defined")

    class Meta:
        unique_together = (("ticket", "field"),)
        verbose_name = _("Ticket custom field value")
        verbose_name_plural = _("Ticket custom field values")


class TicketDependency(models.Model):
    """
    The ticket identified by `ticket` cannot be resolved until the ticket in `depends_on` has been resolved.
    To help enforce this, a helper function `can_be_resolved` on each Ticket instance checks that
    these have all been resolved.
    """

    class Meta:
        unique_together = (("ticket", "depends_on"),)
        verbose_name = _("Ticket dependency")
        verbose_name_plural = _("Ticket dependencies")

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        verbose_name=_("Ticket"),
        related_name="ticketdependency",
    )

    depends_on = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        verbose_name=_("Depends On Ticket"),
        related_name="depends_on",
    )

    def __str__(self):
        return f"{self.ticket} / {self.depends_on}"


def is_a_list_without_empty_element(task_list):
    if not isinstance(task_list, list):
        raise ValidationError(f"{task_list} is not a list")
    for task in task_list:
        if not isinstance(task, str):
            raise ValidationError(f"{task} is not a string")
        if task.strip() == "":
            raise ValidationError("A task cannot be an empty string")


class ChecklistTemplate(models.Model):
    name = models.CharField(verbose_name=_("Name"), max_length=100)
    task_list = models.JSONField(
        verbose_name=_("Task List"), validators=[is_a_list_without_empty_element]
    )

    class Meta:
        verbose_name = _("Checklist Template")
        verbose_name_plural = _("Checklist Templates")

    def __str__(self):
        return self.name


class Checklist(models.Model):
    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        verbose_name=_("Ticket"),
        related_name="checklists",
    )
    name = models.CharField(verbose_name=_("Name"), max_length=100)

    class Meta:
        verbose_name = _("Checklist")
        verbose_name_plural = _("Checklists")

    def __str__(self):
        return self.name

    def create_tasks_from_template(self, template):
        for position, task in enumerate(template.task_list):
            self.tasks.create(description=task, position=position)


class ChecklistTaskQuerySet(models.QuerySet):
    def todo(self):
        return self.filter(completion_date__isnull=True)

    def completed(self):
        return self.filter(completion_date__isnull=False)


class ChecklistTask(models.Model):
    checklist = models.ForeignKey(
        Checklist,
        on_delete=models.CASCADE,
        verbose_name=_("Checklist"),
        related_name="tasks",
    )
    description = models.CharField(verbose_name=_("Description"), max_length=250)
    completion_date = models.DateTimeField(
        verbose_name=_("Completion Date"), null=True, blank=True
    )
    position = models.PositiveSmallIntegerField(
        verbose_name=_("Position"), db_index=True
    )

    objects = ChecklistTaskQuerySet.as_manager()

    class Meta:
        verbose_name = _("Checklist Task")
        verbose_name_plural = _("Checklist Tasks")
        ordering = ("position",)

    def __str__(self):
        return self.description
