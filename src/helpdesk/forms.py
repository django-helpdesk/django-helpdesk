"""
django-helpdesk - A Django powered ticket tracker for small enterprise.

(c) Copyright 2008 Jutda. All Rights Reserved. See LICENSE for details.

forms.py - Definitions of newforms-based forms for creating and maintaining
           tickets.
"""

import logging
from datetime import date, datetime, timedelta
from typing import ClassVar

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from helpdesk import settings as helpdesk_settings
from helpdesk.lib import (
    convert_value,
    get_assignable_users,
    local_today,
    process_attachments,
    safe_template_context,
)
from helpdesk.models import (
    Checklist,
    ChecklistTemplate,
    CustomField,
    FollowUp,
    IgnoreEmail,
    Queue,
    Ticket,
    TicketCC,
    TicketCustomFieldValue,
    TicketDependency,
    UserSettings,
)
from helpdesk.settings import (
    CUSTOMFIELD_DATE_FORMAT,
    CUSTOMFIELD_DATETIME_FORMAT,
    CUSTOMFIELD_TIME_FORMAT,
    CUSTOMFIELD_TO_FIELD_DICT,
    HELPDESK_SHOW_CUSTOM_FIELDS_FOLLOW_UP_LIST,
)
from helpdesk.signals import new_ticket_done
from helpdesk.update_ticket import create_ticket_backlinks
from helpdesk.user import HelpdeskUser
from helpdesk.validators import validate_file_extension

if helpdesk_settings.HELPDESK_KB_ENABLED:
    from helpdesk.models import KBItem

logger = logging.getLogger(__name__)
User = get_user_model()


class CustomFieldMixin:
    """
    Mixin that provides a method to turn CustomFields into an actual field
    """

    def customfield_to_field(self, field, instanceargs):
        # Use TextInput widget by default
        instanceargs["widget"] = forms.TextInput(attrs={"class": "form-control"})
        # if-elif branches start with special cases
        if field.data_type == "varchar":
            fieldclass = forms.CharField
            instanceargs["max_length"] = field.max_length
        elif field.data_type == "text":
            fieldclass = forms.CharField
            instanceargs["widget"] = forms.Textarea(attrs={"class": "form-control"})
            instanceargs["max_length"] = field.max_length
        elif field.data_type == "integer":
            fieldclass = forms.IntegerField
            instanceargs["widget"] = forms.NumberInput(attrs={"class": "form-control"})
        elif field.data_type == "decimal":
            fieldclass = forms.DecimalField
            instanceargs["decimal_places"] = field.decimal_places
            instanceargs["max_digits"] = field.max_length
            instanceargs["widget"] = forms.NumberInput(attrs={"class": "form-control"})
        elif field.data_type == "list":
            fieldclass = forms.ChoiceField
            instanceargs["choices"] = field.get_choices()
            instanceargs["widget"] = forms.Select(attrs={"class": "form-select"})
        else:
            # Try to use the immediate equivalences dictionary
            try:
                fieldclass = CUSTOMFIELD_TO_FIELD_DICT[field.data_type]
                # Change widgets for the following classes
                if fieldclass == forms.DateField:
                    instanceargs["widget"] = forms.DateInput(
                        attrs={"class": "form-control date-field"}
                    )
                elif fieldclass == forms.DateTimeField:
                    instanceargs["widget"] = forms.DateTimeInput(
                        attrs={"class": "form-control datetime-field"}
                    )
                elif fieldclass == forms.TimeField:
                    instanceargs["widget"] = forms.TimeInput(
                        attrs={"class": "form-control time-field"}
                    )
                elif fieldclass == forms.BooleanField:
                    instanceargs["widget"] = forms.CheckboxInput(
                        attrs={"class": "form-check-input"}
                    )

            except KeyError:
                # The data_type was not found anywhere
                raise NameError(f"Unrecognized data_type {field.data_type}")

        self.fields[f"custom_{field.name}"] = fieldclass(**instanceargs)


class EditTicketForm(CustomFieldMixin, forms.ModelForm):
    class Meta:
        model = Ticket
        exclude = (
            "created",
            "modified",
            "status",
            "on_hold",
            "resolution",
            "last_escalation",
            "assigned_to",
            "secret_key",
        )

    class Media:
        js = ("helpdesk/js/init_due_date.js", "helpdesk/js/init_datetime_classes.js")

    def __init__(self, *args, user=None, **kwargs):
        """
        Add any custom fields that are defined to the form

        The queue can be changed to one the user may create tickets in, or
        left as it is. Likewise, the knowledge base item can be changed to one
        the user can access. Without a user, only the current values are offered.
        """
        super().__init__(*args, **kwargs)

        # Since title is max 100 characters limit it in editing
        if "title" in self.fields:
            self.fields["title"].max_length = Ticket._meta.get_field("title").max_length
            self.fields["title"].widget.attrs["maxlength"] = Ticket._meta.get_field(
                "title"
            ).max_length

        # Disable and add help_text to the merged_to field on this form
        self.fields["merged_to"].disabled = True
        # A disabled field's value is ignored on submit, so its queryset only
        # decides what is rendered. Left at the default manager it listed the id
        # and title of every ticket in the installation, including queues the
        # viewer cannot open, so it is narrowed to the value actually in use.
        self.fields["merged_to"].queryset = Ticket.objects.filter(
            pk=self.instance.merged_to_id
        )
        self.fields["merged_to"].help_text = _(
            "This ticket is merged into the selected ticket."
        )

        # If there is only a single queue configured, there is nothing
        # meaningful to choose, so hide the field entirely.
        if "queue" in self.fields:
            allowed = Q(pk=self.instance.queue_id)
            if user is not None:
                allowed |= Q(pk__in=[q.pk for q in HelpdeskUser(user).get_queues()])
            queues = Queue.objects.filter(allowed)
            self.fields["queue"].queryset = queues
            if queues.count() == 1:
                self.fields["queue"].initial = queues.first().pk
                self.fields["queue"].widget = forms.HiddenInput()

        if "kbitem" in self.fields:
            allowed = Q(pk=self.instance.kbitem_id)
            if user is not None:
                categories = HelpdeskUser(user).get_allowed_kb_categories()
                allowed |= Q(category__in=categories)
            kbitems = self.fields["kbitem"].queryset
            self.fields["kbitem"].queryset = kbitems.filter(allowed)

        for field in CustomField.objects.all():
            initial_value = None
            try:
                current_value = TicketCustomFieldValue.objects.get(
                    ticket=self.instance, field=field
                )
                initial_value = current_value.value
                # Attempt to convert from fixed format string to date/time data
                # type
                if "datetime" == current_value.field.data_type:
                    initial_value = datetime.strptime(
                        initial_value, CUSTOMFIELD_DATETIME_FORMAT
                    ).replace(tzinfo=timezone.get_current_timezone())
                elif "date" == current_value.field.data_type:
                    initial_value = datetime.strptime(
                        initial_value, CUSTOMFIELD_DATE_FORMAT
                    ).replace(tzinfo=timezone.get_current_timezone())
                elif "time" == current_value.field.data_type:
                    initial_value = datetime.strptime(
                        initial_value, CUSTOMFIELD_TIME_FORMAT
                    ).replace(tzinfo=timezone.get_current_timezone())
                # If it is boolean field, transform the value to a real boolean
                # instead of a string
                elif "boolean" == current_value.field.data_type:
                    initial_value = "True" == initial_value
            except (TicketCustomFieldValue.DoesNotExist, ValueError, TypeError):
                # ValueError error if parsing fails, using initial_value = current_value.value
                # TypeError if parsing None type
                pass
            instanceargs = {
                "label": field.label,
                "help_text": field.help_text,
                "required": field.required,
                "initial": initial_value,
            }

            self.customfield_to_field(field, instanceargs)

    def save(self, *args, **kwargs):
        for field, value in self.cleaned_data.items():
            if field.startswith("custom_"):
                field_name = field.replace("custom_", "", 1)
                customfield = CustomField.objects.get(name=field_name)
                try:
                    cfv = TicketCustomFieldValue.objects.get(
                        ticket=self.instance, field=customfield
                    )
                except ObjectDoesNotExist:
                    cfv = TicketCustomFieldValue(
                        ticket=self.instance, field=customfield
                    )

                cfv.value = convert_value(value)
                cfv.save()

        return super().save(*args, **kwargs)


class EditTicketCustomFieldForm(EditTicketForm):
    """
    Uses the EditTicketForm logic to provide a form for Ticket custom fields.
    """

    def __init__(self, *args, **kwargs):
        """
        Add any custom fields that are defined to the form
        """
        super().__init__(*args, **kwargs)

        if HELPDESK_SHOW_CUSTOM_FIELDS_FOLLOW_UP_LIST:
            fields = list(self.fields)
            for field in fields:
                if (
                    field != "id"
                    and field.replace("custom_", "", 1)
                    not in HELPDESK_SHOW_CUSTOM_FIELDS_FOLLOW_UP_LIST
                ):
                    self.fields.pop(field, None)

    @cached_property
    def changed_data(self):
        """Compare custom fields as Python objects, since stored values are strings."""
        changed = [
            name for name in super().changed_data if not name.startswith("custom_")
        ]
        for name, field in self.fields.items():
            if not name.startswith("custom_"):
                continue
            try:
                initial = field.to_python(field.initial)
                value = field.to_python(self[name].data)
            except ValidationError:
                changed.append(name)
                continue
            if initial != value:
                changed.append(name)
        return changed

    def save(self, *args, **kwargs):
        # if form is saved in a ticket update, it is passed
        # a followup instance to trace custom fields changes
        if "followup" in kwargs:
            followup = kwargs.pop("followup", None)

            for field in self.changed_data:
                if field.startswith("custom_"):
                    followup.ticketchange_set.create(
                        field=field.replace("custom_", "", 1),
                        old_value=self.fields[field].initial,
                        new_value=self.cleaned_data[field],
                    )

        super().save(*args, **kwargs)

    class Meta:
        model = Ticket
        fields = (
            "id",
            "merged_to",
        )


class EditFollowUpForm(forms.ModelForm):
    copy_to_ticket = forms.BooleanField(
        required=False,
        label=_("Copy instead of moving"),
        help_text=_(
            "Keep the original follow-up and copy the title, comment and attachments to the selected ticket. No email is sent; status changes and time spent are not copied. Check Public before sharing with the destination submitter."
        ),
    )

    class Meta:
        model = FollowUp
        exclude = (
            "date",
            "user",
        )

    def __init__(self, *args, **kwargs):
        """Filter not opened tickets here."""
        super().__init__(*args, **kwargs)
        self.fields["ticket"].queryset = Ticket.objects.filter(
            status__in=Ticket.OPEN_STATUSES
        )

    def clean(self):
        cleaned_data = super().clean()
        if (
            cleaned_data.get("copy_to_ticket")
            and not helpdesk_settings.HELPDESK_ENABLE_FOLLOWUP_COPY
        ):
            raise forms.ValidationError(_("Copying follow-ups is disabled."))
        return cleaned_data


class AbstractTicketForm(CustomFieldMixin, forms.Form):
    """
    Contain all the common code and fields between "TicketForm" and
    "PublicTicketForm". This Form is not intended to be used directly.
    """

    queue = forms.ChoiceField(
        widget=forms.Select(attrs={"class": "form-control"}),
        label=_("Queue"),
        required=True,
        choices=(),
    )

    title = forms.CharField(
        max_length=200,
        required=True,
        widget=forms.TextInput(attrs={"class": "form-control"}),
        label=_("Summary of the problem"),
    )

    body = forms.CharField(
        widget=forms.Textarea(attrs={"class": "form-control"}),
        label=_("Description of your issue"),
        required=True,
        help_text=_("Please be as descriptive as possible and include all details"),
    )

    priority = forms.ChoiceField(
        widget=forms.Select(attrs={"class": "form-control"}),
        choices=Ticket.PRIORITY_CHOICES,
        required=True,
        initial=getattr(settings, "HELPDESK_PUBLIC_TICKET_PRIORITY", "3"),
        label=_("Priority"),
        help_text=_("Please select a priority carefully. If unsure, leave it as '3'."),
    )

    due_date = forms.DateTimeField(
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
        required=False,
        input_formats=[
            CUSTOMFIELD_DATE_FORMAT,
            CUSTOMFIELD_DATETIME_FORMAT,
            "%d/%m/%Y",
            "%m/%d/%Y",
            "%d.%m.%Y",
        ],
        label=_("Due on"),
    )

    if helpdesk_settings.HELPDESK_ENABLE_ATTACHMENTS:
        attachment = forms.FileField(
            widget=forms.FileInput(attrs={"class": "form-control-file"}),
            required=False,
            label=_("Attach File"),
            help_text=_(
                "You can attach a file to this ticket. "
                "Only file types such as plain text (.txt), "
                "a document (.pdf, .docx, or .odt), "
                "or screenshot (.png or .jpg) may be uploaded."
            ),
            validators=[validate_file_extension],
        )

    class Media:
        js = ("helpdesk/js/init_due_date.js", "helpdesk/js/init_datetime_classes.js")

    def __init__(self, kbcategory=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if helpdesk_settings.HELPDESK_KB_ENABLED and kbcategory:
            self.fields["kbitem"] = forms.ChoiceField(
                widget=forms.Select(attrs={"class": "form-control"}),
                required=False,
                label=_("Knowledge Base Item"),
                choices=[
                    (kbi.pk, kbi.title)
                    for kbi in KBItem.objects.filter(
                        category=kbcategory.pk, enabled=True
                    )
                ],
            )

    def _add_form_custom_fields(self, staff_only_filter=None):
        if staff_only_filter is None:
            queryset = CustomField.objects.all()
        else:
            queryset = CustomField.objects.filter(staff_only=staff_only_filter)

        for field in queryset:
            instanceargs = {
                "label": field.label,
                "help_text": field.help_text,
                "required": field.required,
            }

            self.customfield_to_field(field, instanceargs)

    def _get_queue(self):
        # this procedure is re-defined for public submission form
        return Queue.objects.get(id=int(self.cleaned_data["queue"]))

    def _create_ticket(self):
        queue = self._get_queue()
        kbitem = None
        if "kbitem" in self.cleaned_data:
            kbitem = KBItem.objects.get(id=int(self.cleaned_data["kbitem"]))

        ticket = Ticket(
            title=self.cleaned_data["title"],
            submitter_email=self.cleaned_data["submitter_email"],
            created=timezone.now(),
            status=Ticket.OPEN_STATUS,
            queue=queue,
            description=self.cleaned_data["body"],
            priority=self.cleaned_data.get(
                "priority", getattr(settings, "HELPDESK_PUBLIC_TICKET_PRIORITY", "3")
            ),
            due_date=self.cleaned_data.get(
                "due_date", getattr(settings, "HELPDESK_PUBLIC_TICKET_DUE_DATE", None)
            )
            or None,
            kbitem=kbitem,
        )

        return ticket, queue

    def _create_custom_fields(self, ticket):
        ticket.save_custom_field_values(self.cleaned_data)

    def _create_follow_up(self, ticket, title, user=None):
        followup = FollowUp(
            ticket=ticket,
            title=title,
            date=timezone.now(),
            public=True,
            comment=self.cleaned_data["body"],
        )
        if user:
            followup.user = user
        return followup

    def _attach_files_to_follow_up(self, followup):
        files = self.cleaned_data.get("attachment")
        if files:
            files = process_attachments(followup, [files])
        return files

    @staticmethod
    def _send_messages(ticket, queue, followup, files, user=None):
        context = safe_template_context(ticket)
        context["comment"] = followup.comment

        roles = {
            "submitter": ("newticket_submitter", context),
            "new_ticket_cc": ("newticket_cc", context),
            "ticket_cc": ("newticket_cc", context),
        }
        if (
            ticket.assigned_to
            and ticket.assigned_to.usersettings_helpdesk.email_on_ticket_assign
        ):
            roles["assigned_to"] = ("assigned_owner", context)
        sent_to = set()
        ticket.send(
            roles,
            sent_to=sent_to,
            fail_silently=True,
            files=files,
        )
        followup.email_recipients = sorted(sent_to)
        followup.save()


class TicketForm(AbstractTicketForm):
    """
    Ticket Form for registered users.
    """

    submitter_email = forms.EmailField(
        required=False,
        label=_("Submitter E-Mail Address"),
        widget=forms.TextInput(attrs={"class": "form-control", "type": "email"}),
        help_text=_(
            "This e-mail address will receive copies of all public "
            "updates to this ticket."
        ),
    )
    assigned_to = forms.ChoiceField(
        widget=(
            forms.Select(attrs={"class": "form-control"})
            if not helpdesk_settings.HELPDESK_CREATE_TICKET_HIDE_ASSIGNED_TO
            else forms.HiddenInput()
        ),
        required=False,
        label=_("Case owner"),
        help_text=_(
            "If you select an owner other than yourself, they'll be "
            "e-mailed details of this ticket immediately."
        ),
        choices=(),
    )

    def __init__(
        self, instance=None, queue_choices=None, body_reqd=True, *args, **kwargs
    ):
        """
        Add any custom fields that are defined to the form.
        The view will have injected extra kwargs into the form init
        by calling the views get_form_kwargs() which must be removed before
        calling super() because the django.forms.forms.BaseForm only
        supports specific kwargs and so will crash and burn if they are left in
        """
        super().__init__(*args, **kwargs)
        if queue_choices:
            self.fields["queue"].choices = queue_choices
            # If there is only a single queue to choose from, there is
            # nothing meaningful to choose, so hide the field and default
            # to it.
            if len(queue_choices) == 1:
                self.initial["queue"] = queue_choices[0][0]
                self.fields["queue"].widget = forms.HiddenInput()
        self.fields["body"].required = body_reqd
        self.fields["assigned_to"].choices = [("", "--------")] + [
            (u.id, u.get_username())
            for u in get_assignable_users(
                helpdesk_settings.HELPDESK_STAFF_ONLY_TICKET_OWNERS
            )
        ]
        self._add_form_custom_fields()

    def save(self, user):
        """
        Writes and returns a Ticket() object
        """

        ticket, queue = self._create_ticket()
        if self.cleaned_data["assigned_to"]:
            try:
                u = User.objects.get(id=self.cleaned_data["assigned_to"])
                ticket.assigned_to = u
            except User.DoesNotExist:
                ticket.assigned_to = None
        ticket.save()

        self._create_custom_fields(ticket)

        if self.cleaned_data["assigned_to"]:
            title = _("Ticket Opened & Assigned to %(name)s") % {
                "name": ticket.get_assigned_to or _("<invalid user>")
            }
        else:
            title = _("Ticket Opened")
        followup = self._create_follow_up(ticket, title=title, user=user)
        followup.save()

        if helpdesk_settings.HELPDESK_ENABLE_ATTACHMENTS:
            files = self._attach_files_to_follow_up(followup)
        else:
            files = None

        self._send_messages(
            ticket=ticket, queue=queue, followup=followup, files=files, user=user
        )

        create_ticket_backlinks(ticket, followup, user=user)

        # emit signal when the TicketForm.save is done
        new_ticket_done.send(sender="TicketForm", ticket=ticket)

        return ticket


class PublicTicketForm(AbstractTicketForm):
    """
    Ticket Form creation for all users (public-facing).
    """

    submitter_email = forms.EmailField(
        widget=forms.TextInput(attrs={"class": "form-control", "type": "email"}),
        required=True,
        label=_("Your E-Mail Address"),
        help_text=_("We will e-mail you when your ticket is updated."),
    )

    def __init__(self, hidden_fields=(), readonly_fields=(), *args, **kwargs):
        """
        Add any (non-staff) custom fields that are defined to the form
        """
        super().__init__(*args, **kwargs)
        self._add_form_custom_fields(False)

        for field in self.fields:
            if field in hidden_fields:
                self.fields[field].widget = forms.HiddenInput()
            if field in readonly_fields:
                self.fields[field].disabled = True

        field_deletion_table = {
            "queue": "HELPDESK_PUBLIC_TICKET_QUEUE",
            "priority": "HELPDESK_PUBLIC_TICKET_PRIORITY",
            "due_date": "HELPDESK_PUBLIC_TICKET_DUE_DATE",
        }

        for field_name, field_setting_key in field_deletion_table.items():
            has_settings_default_value = getattr(settings, field_setting_key, None)
            if has_settings_default_value is not None or (
                "HELPDESK_PUBLIC_TICKET_DUE_DATE" == field_setting_key
                and hasattr(settings, field_setting_key)
            ):
                del self.fields[field_name]

        public_queues = Queue.objects.filter(allow_public_submission=True)

        if len(public_queues) == 0:
            logger.warning(
                "There are no public queues defined - public ticket creation is impossible"
            )

        if "queue" in self.fields:
            self.fields["queue"].choices = [("", "--------")] + [
                (q.id, q.title) for q in public_queues
            ]

    def _get_queue(self):
        if getattr(settings, "HELPDESK_PUBLIC_TICKET_QUEUE", None) is not None:
            # force queue to be the pre-defined one
            # (only for public submissions)
            public_queue = Queue.objects.filter(
                slug=settings.HELPDESK_PUBLIC_TICKET_QUEUE
            ).first()
            if not public_queue:
                logger.fatal(
                    "Public queue '%s' is configured as default but can't be found",
                    settings.HELPDESK_PUBLIC_TICKET_QUEUE,
                )
            return public_queue
        else:
            # get the queue user entered
            return Queue.objects.get(id=int(self.cleaned_data["queue"]))

    def save(self, user):
        """
        Writes and returns a Ticket() object
        """
        ticket, queue = self._create_ticket()
        if queue.default_owner and not ticket.assigned_to:
            ticket.assigned_to = queue.default_owner
        ticket.save()

        self._create_custom_fields(ticket)

        followup = self._create_follow_up(
            ticket, title=_("Ticket Opened Via Web"), user=user
        )
        followup.save()

        files = self._attach_files_to_follow_up(followup)

        self._send_messages(ticket=ticket, queue=queue, followup=followup, files=files)

        create_ticket_backlinks(ticket, followup, user=user)

        # emit signal when the PublicTicketForm.save is done
        new_ticket_done.send(sender="PublicTicketForm", ticket=ticket)

        return ticket


class UserSettingsForm(forms.ModelForm):
    class Meta:
        model = UserSettings
        exclude: ClassVar[list] = ["user", "settings_pickled"]


class EmailIgnoreForm(forms.ModelForm):
    class Meta:
        model = IgnoreEmail
        fields = ("queues", "name", "email_address", "keep_in_mailbox")
        widgets: ClassVar[dict[str, forms.Widget]] = {
            "queues": forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "email_address": forms.EmailInput(attrs={"class": "form-control"}),
            "keep_in_mailbox": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class TicketCCForm(forms.ModelForm):
    """Adds either an email address or helpdesk user as a CC on a Ticket. Used for processing POST requests."""

    class Meta:
        model = TicketCC
        exclude = ("ticket",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = get_assignable_users(
            helpdesk_settings.HELPDESK_STAFF_ONLY_TICKET_CC
        )


class TicketCCEditForm(forms.ModelForm):
    """Edit permissions for an existing ticket CC."""

    class Meta:
        model = TicketCC
        fields = ("can_view", "can_update")


class TicketCCUserForm(forms.ModelForm):
    """Adds a helpdesk user as a CC on a Ticket"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = get_assignable_users(
            helpdesk_settings.HELPDESK_STAFF_ONLY_TICKET_CC
        )

    class Meta:
        model = TicketCC
        exclude = (
            "ticket",
            "email",
        )


class TicketCCEmailForm(forms.ModelForm):
    """Adds an email address as a CC on a Ticket"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    class Meta:
        model = TicketCC
        exclude = (
            "ticket",
            "user",
        )


class TicketDependencyForm(forms.ModelForm):
    """Adds a different ticket as a dependency for this Ticket"""

    class Meta:
        model = TicketDependency
        fields = ("depends_on",)

    def __init__(self, ticket, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)

        # Only open tickets the user may open, except myself, existing
        # dependencies and parents
        accessible = (
            HelpdeskUser(user).accessible_tickets()
            if user is not None
            else Ticket.objects.none()
        )
        self.fields["depends_on"].queryset = (
            accessible.filter(status__in=Ticket.OPEN_STATUSES)
            .exclude(id=ticket.id)
            .exclude(depends_on__ticket=ticket)
            .exclude(ticketdependency__depends_on=ticket)
        )


class TicketResolvesForm(forms.ModelForm):
    """Adds this ticket as a dependency for a different ticket"""

    class Meta:
        model = TicketDependency
        fields = ("ticket",)

    def __init__(self, ticket, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)

        # Only open tickets the user may open, except myself, existing
        # dependencies and parents
        accessible = (
            HelpdeskUser(user).accessible_tickets()
            if user is not None
            else Ticket.objects.none()
        )
        self.fields["ticket"].queryset = (
            accessible.filter(status__in=Ticket.OPEN_STATUSES)
            .exclude(id=ticket.id)
            .exclude(depends_on__ticket=ticket)
            .exclude(ticketdependency__depends_on=ticket)
        )


class MultipleTicketSelectForm(forms.Form):
    tickets = forms.ModelMultipleChoiceField(
        label=_("Tickets to merge"),
        queryset=Ticket.objects.none(),
        widget=forms.SelectMultiple(attrs={"class": "form-control"}),
    )

    def __init__(self, *args, user=None, **kwargs):
        """The choices are narrowed to what `user` may open.

        This queryset is the only permission check on the tickets being
        merged: merge_tickets() trusts the validated selection and does not
        re-check each ticket. Widening it would let users merge tickets they
        cannot access.
        """
        super().__init__(*args, **kwargs)
        tickets = (
            HelpdeskUser(user).accessible_tickets()
            if user is not None
            else Ticket.objects.none()
        )
        self.fields["tickets"].queryset = tickets.filter(merged_to=None)

    def clean_tickets(self):
        tickets = self.cleaned_data.get("tickets")
        if len(tickets) < 2:
            raise ValidationError(_("Please choose at least 2 tickets."))
        if len(tickets) > 4:
            raise ValidationError(_("Impossible to merge more than 4 tickets..."))
        queues = tickets.order_by("queue").distinct().values_list("queue", flat=True)
        if len(queues) != 1:
            raise ValidationError(
                _(
                    "All selected tickets must share the same queue in order to be merged."
                )
            )
        return tickets


class ChecklistTemplateForm(forms.ModelForm):
    name = forms.CharField(
        widget=forms.TextInput(attrs={"class": "form-control"}),
        required=True,
    )
    task_list = forms.JSONField(widget=forms.HiddenInput())

    class Meta:
        model = ChecklistTemplate
        fields = ("name", "task_list")

    def clean_task_list(self):
        task_list = self.cleaned_data["task_list"]
        return [task.strip() for task in task_list]


class ChecklistForm(forms.ModelForm):
    name = forms.CharField(
        widget=forms.TextInput(attrs={"class": "form-control"}),
        required=True,
    )

    class Meta:
        model = Checklist
        fields = ("name",)


class CreateChecklistForm(ChecklistForm):
    checklist_template = forms.ModelChoiceField(
        label=_("Template"),
        queryset=ChecklistTemplate.objects.all(),
        widget=forms.Select(attrs={"class": "form-control"}),
        required=False,
    )

    class Meta(ChecklistForm.Meta):
        fields = ("checklist_template", "name")


class FormControlDeleteFormSet(forms.BaseInlineFormSet):
    deletion_widget = forms.CheckboxInput(attrs={"class": "form-check-input"})


class ReportDateField(forms.DateField):
    default_validators: ClassVar = [
        MinValueValidator(date(1900, 1, 1)),
        MaxValueValidator(date(2999, 12, 31)),
    ]

    def __init__(self, **kwargs):
        super().__init__(
            required=False,
            input_formats=["%Y-%m-%d"],
            widget=forms.DateInput(
                format="%Y-%m-%d",
                attrs={"type": "date", "class": "form-control form-control-sm"},
            ),
            **kwargs,
        )


class ReportDateRangeForm(forms.Form):
    PERIODS: ClassVar = [
        ("30d", _("Last 30 days")),
        ("90d", _("Last 90 days")),
        ("year", _("This year")),
    ]

    period = forms.ChoiceField(choices=PERIODS, required=False)
    date_from = ReportDateField(label=_("From"))
    date_to = ReportDateField(label=_("To"))

    def clean(self):
        cleaned_data = super().clean()
        date_from = cleaned_data.get("date_from")
        date_to = cleaned_data.get("date_to")
        if date_from and date_to and date_from > date_to:
            raise ValidationError(_("The start date must not be after the end date."))
        return cleaned_data

    def get_range(self):
        today = local_today()
        period = self.cleaned_data["period"]
        if period == "30d":
            return today - timedelta(days=29), today
        if period == "90d":
            return today - timedelta(days=89), today
        if period == "year":
            return today.replace(month=1, day=1), today
        return self.cleaned_data["date_from"], self.cleaned_data["date_to"]

    def get_range_label(self):
        period = self.cleaned_data["period"]
        if period:
            return dict(self.PERIODS)[period]
        date_from = self.cleaned_data["date_from"]
        date_to = self.cleaned_data["date_to"]
        if date_from and date_to:
            return f"{date_format(date_from)} – {date_format(date_to)}"
        if date_from:
            return _("Since %(date)s") % {"date": date_format(date_from)}
        if date_to:
            return _("Until %(date)s") % {"date": date_format(date_to)}
        return _("All time")
