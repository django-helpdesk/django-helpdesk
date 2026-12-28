import re

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.template import Context
from django.template.base import render_value_in_context
from django.utils import timezone
from django.utils.translation import gettext as _

from helpdesk import settings as helpdesk_settings
from helpdesk.decorators import (
    is_helpdesk_staff,
)
from helpdesk.lib import process_attachments, safe_template_context
from helpdesk.models import (
    FollowUp,
    Ticket,
    TicketCC,
)
from helpdesk.signals import update_ticket_done
from helpdesk.user import HelpdeskUser

User = get_user_model()

# Match #42 style ticket references but skip HTML like &#39;
TICKET_REF_RE = re.compile(r"(?:[^&]|\b|^)#(\d+)\b")

# Match {{ ticket.title }} or {{ ticket.queue.title }}, without filters
COMMENT_VARIABLE_RE = re.compile(r"\{\{\s*((?:ticket|queue)(?:\.\w+){1,2})\s*\}\}")

# Characters that the variables of a single comment may add in total
COMMENT_VARIABLES_MAX_LENGTH = 1_000_000


def expand_comment_variables(comment, ticket):
    """
    Replace the ticket and queue variables of a comment with their value.

    The comment is not a Django template: filters, tags and any other
    expression are left as typed. Unknown fields are replaced with nothing.
    """
    if "{{" not in comment:
        return comment

    variables = safe_template_context(ticket)
    display_context = Context(autoescape=False)
    remaining = COMMENT_VARIABLES_MAX_LENGTH

    def expand(match):
        nonlocal remaining
        value = variables
        for name in match.group(1).split("."):
            if not isinstance(value, dict) or name not in value:
                return ""
            value = value[name]
        # Formats dates and numbers as a template would
        rendered = render_value_in_context(value, display_context)
        if len(rendered) > remaining:
            return match.group(0)
        remaining -= len(rendered)
        return rendered

    return COMMENT_VARIABLE_RE.sub(expand, comment)


def create_ticket_backlinks(source_ticket, followup, user=None):
    if not helpdesk_settings.HELPDESK_ENABLE_BACKLINKS:
        # If this feature is toggled off then do not do it
        return

    if not (user and hasattr(user, "is_authenticated") and user.is_authenticated):
        return

    text = followup.comment or ""
    referenced_ids = set()
    for match in TICKET_REF_RE.finditer(text):
        try:
            ticket_id = int(match.group(1))
        except ValueError:
            continue
        if ticket_id != source_ticket.id:
            referenced_ids.add(ticket_id)

    if not referenced_ids:
        return

    referenced_tickets = Ticket.objects.filter(id__in=referenced_ids).select_related(
        "queue"
    )

    huser = HelpdeskUser(user)
    referenced_tickets = [t for t in referenced_tickets if huser.can_access_ticket(t)]

    if not referenced_tickets:
        return

    backlink_title = _("Referenced in ticket #%(ticket_id)s") % {
        "ticket_id": source_ticket.id
    }
    already_linked = set(
        FollowUp.objects.filter(
            ticket__in=referenced_tickets, title=backlink_title
        ).values_list("ticket_id", flat=True)
    )

    for ref_ticket in referenced_tickets:
        if ref_ticket.id in already_linked:
            continue
        FollowUp.objects.create(
            ticket=ref_ticket,
            title=backlink_title,
            date=timezone.now(),
            public=False,
            user=user,
        )


def add_staff_subscription(user: User, ticket: Ticket) -> None:
    """Auto subscribe the staff member if that's what the settings say and the
    user is authenticated and a staff member"""
    if (
        helpdesk_settings.HELPDESK_AUTO_SUBSCRIBE_ON_TICKET_RESPONSE
        and user.is_authenticated
        and return_ticketccstring_and_show_subscribe(user, ticket)[1]
    ):
        subscribe_to_ticket_updates(ticket, user.id)


def return_ticketccstring_and_show_subscribe(user, ticket):
    """used in view_ticket() and followup_edit()"""
    # create the ticketcc_string and check whether current user is already
    # subscribed
    username = user.get_username().upper()
    try:
        useremail = user.email.upper()
    except AttributeError:
        useremail = ""
    strings_to_check = []
    strings_to_check.append(username)
    strings_to_check.append(useremail)

    ticketcc_string = ""
    all_ticketcc = ticket.ticketcc_set.all()
    counter_all_ticketcc = len(all_ticketcc) - 1
    show_subscribe = True
    for i, ticketcc in enumerate(all_ticketcc):
        ticketcc_this_entry = str(ticketcc.display)
        ticketcc_string += ticketcc_this_entry
        if i < counter_all_ticketcc:
            ticketcc_string += ", "
        if strings_to_check.__contains__(ticketcc_this_entry.upper()):
            show_subscribe = False

    # check whether current user is a submitter or assigned to ticket
    assignedto_username = str(ticket.assigned_to).upper()
    strings_to_check = []
    if ticket.submitter_email is not None:
        submitter_email = ticket.submitter_email.upper()
        strings_to_check.append(submitter_email)
    strings_to_check.append(assignedto_username)
    if strings_to_check.__contains__(username) or strings_to_check.__contains__(
        useremail
    ):
        show_subscribe = False

    return ticketcc_string, show_subscribe


def subscribe_to_ticket_updates(
    ticket, user_id=None, email=None, can_view=True, can_update=False
):
    if ticket is not None:
        queryset = TicketCC.objects.filter(ticket=ticket, user_id=user_id, email=email)

        # Don't create duplicate entries for subscribers
        if queryset.count() > 0:
            return queryset.first()

        if user_id is None and len(email) < 5:
            raise ValidationError(
                _(
                    "When you add somebody on Cc, you must provide either a User or a valid email. Email: {}"
                ).format(email)
            )

        return ticket.ticketcc_set.create(
            user_id=user_id, email=email, can_view=can_view, can_update=can_update
        )


def get_and_set_ticket_status(
    new_status: int, ticket: Ticket, follow_up: FollowUp
) -> tuple[str, int]:
    """Performs comparison on previous status to new status,
    updating the title as required.

    Returns:
        The old status as a display string, old status code string
    """
    old_status_str = ticket.get_status_display()
    old_status = ticket.status
    if new_status != ticket.status:
        ticket.status = new_status
        ticket.save()
        follow_up.new_status = new_status
        if follow_up.title:
            follow_up.title += f" and {ticket.get_status_display()}"
        else:
            follow_up.title = f"{ticket.get_status_display()}"

    if not follow_up.title:
        if follow_up.comment:
            follow_up.title = _("Comment")
        else:
            follow_up.title = _("Updated")

    follow_up.save()
    return old_status_str, old_status


def process_email_notifications_for_ticket_update(
    public: bool,
    ticket: Ticket,
    follow_up: FollowUp,
    context: dict,
    messages_sent_to: set[str],
    files: list[tuple[str, str]],
    reassigned: bool = False,
    sent_to: set[str] | None = None,
):
    """
    Sends email notifications when the ticket is updated in any way.
    """
    # If the setting is enabled and this is a private follow-up, skip all email notifications
    if helpdesk_settings.HELPDESK_PRIVATE_FOLLOWUP_MEANS_NO_EMAILS and not public:
        return

    template_prefix = get_email_template_prefix(reassigned, follow_up)
    if helpdesk_settings.HELPDESK_NOTIFY_SUBMITTER_FOR_ALL_TICKET_CHANGES or (
        public
        and (
            follow_up.comment
            or (
                follow_up.new_status
                in (
                    Ticket.RESOLVED_STATUS,
                    Ticket.CLOSED_STATUS,
                    Ticket.REOPENED_STATUS,
                )
            )
        )
    ):
        submitter_prefix = "updated_" if reassigned else template_prefix
        if follow_up.new_status == Ticket.REOPENED_STATUS:
            submitter_prefix = "reopened_"
        messages_sent_to.update(
            ticket.send(
                {
                    "submitter": (submitter_prefix + "submitter", context),
                },
                dont_send_to=messages_sent_to,
                sent_to=sent_to,
                fail_silently=True,
                files=files,
            )
        )
    if ticket.assigned_to and (
        ticket.assigned_to.usersettings_helpdesk.email_on_ticket_change
        or (
            reassigned
            and ticket.assigned_to.usersettings_helpdesk.email_on_ticket_assign
        )
    ):
        messages_sent_to.update(
            ticket.send(
                {"assigned_to": (template_prefix + "owner", context)},
                dont_send_to=messages_sent_to,
                sent_to=sent_to,
                fail_silently=True,
                files=files,
            )
        )

    dont_send_to = set(messages_sent_to)
    if not public:
        # A private follow-up only reaches the CCs who are staff with access
        # to the ticket.
        dont_send_to.update(
            cc.email_address
            for cc in ticket.ticketcc_set.select_related("user")
            if not (
                cc.user
                and is_helpdesk_staff(cc.user)
                and HelpdeskUser(cc.user).can_access_ticket(ticket)
            )
        )
    messages_sent_to.update(
        ticket.send(
            {"ticket_cc": (template_prefix + "cc", context)},
            dont_send_to=dont_send_to,
            sent_to=sent_to,
            fail_silently=True,
            files=files,
        )
    )


def get_email_template_prefix(reassigned, follow_up: FollowUp) -> str:
    if reassigned:
        return "assigned_"
    elif follow_up.new_status == Ticket.RESOLVED_STATUS:
        return "resolved_"
    elif follow_up.new_status == Ticket.CLOSED_STATUS:
        return "closed_"
    elif follow_up.new_status == Ticket.REOPENED_STATUS:
        return "reopened_"
    else:
        return "updated_"


def update_ticket(
    user,
    ticket,
    title=None,
    comment="",
    files=None,
    public=False,
    owner=-1,
    priority=-1,
    queue=-1,
    new_status=None,
    time_spent=None,
    due_date=None,
    new_checklists=None,
    message_id=None,
    customfields_form=None,
):
    if title is None:
        title = ticket.title
    if priority == -1:
        priority = ticket.priority
    if queue == -1:
        queue = ticket.queue.id
    if new_status is None:
        new_status = ticket.status
    if new_checklists is None:
        new_checklists = {}

    # Only staff comments may embed ticket and queue fields.
    if is_helpdesk_staff(user):
        comment = expand_comment_variables(comment, ticket)

    if owner == -1 and ticket.assigned_to:
        owner = ticket.assigned_to.id

    f = FollowUp(
        ticket=ticket,
        date=timezone.now(),
        comment=comment,
        time_spent=time_spent,
        message_id=message_id,
        title=title,
    )

    if is_helpdesk_staff(user):
        f.user = user

    f.public = public

    reassigned = False

    old_owner = ticket.assigned_to
    if owner != -1:
        if owner != 0 and (
            (ticket.assigned_to and owner != ticket.assigned_to.id)
            or not ticket.assigned_to
        ):
            new_user = User.objects.get(id=owner)
            f.title = _("Assigned to %(username)s") % {
                "username": new_user.get_username(),
            }
            ticket.assigned_to = new_user
            reassigned = True
        # user changed owner to 'unassign'
        elif owner == 0 and ticket.assigned_to is not None:
            f.title = _("Unassigned")
            ticket.assigned_to = None

    old_status_str, old_status = get_and_set_ticket_status(new_status, ticket, f)

    files = process_attachments(f, files) if files else []

    if title and title != ticket.title:
        f.ticketchange_set.create(
            field=_("Title"),
            old_value=ticket.title,
            new_value=title,
        )
        ticket.title = title

    if new_status != old_status:
        f.ticketchange_set.create(
            field=_("Status"),
            old_value=old_status_str,
            new_value=ticket.get_status_display(),
        )

    if ticket.assigned_to != old_owner:
        f.ticketchange_set.create(
            field=_("Owner"),
            old_value=old_owner,
            new_value=ticket.assigned_to if ticket.assigned_to else _("Unassigned"),
        )

    if priority != ticket.priority:
        f.ticketchange_set.create(
            field=_("Priority"),
            old_value=ticket.priority,
            new_value=priority,
        )
        ticket.priority = priority

    if queue != ticket.queue.id:
        f.ticketchange_set.create(
            field=_("Queue"),
            old_value=ticket.queue.id,
            new_value=queue,
        )
        ticket.queue_id = queue

    if due_date and due_date != ticket.due_date:
        f.ticketchange_set.create(
            field=_("Due on"),
            old_value=ticket.due_date,
            new_value=due_date,
        )
        ticket.due_date = due_date

    # save custom fields and ticket changes
    if customfields_form and customfields_form.is_valid():
        customfields_form.save(followup=f)

    for checklist in ticket.checklists.all():
        if checklist.id not in new_checklists:
            continue
        new_completed_tasks = new_checklists[checklist.id]
        for task in checklist.tasks.all():
            changed = None

            # Add completion if it was not done yet
            if not task.completion_date and task.id in new_completed_tasks:
                task.completion_date = timezone.now()
                changed = "completed"
            # Remove it if it was done before
            elif task.completion_date and task.id not in new_completed_tasks:
                task.completion_date = None
                changed = "uncompleted"

            # Save and add ticket change if task state has changed
            if changed:
                task.save(update_fields=["completion_date"])
                f.ticketchange_set.create(
                    field=f"[{checklist.name}] {task.description}",
                    old_value=_("To do") if changed == "completed" else _("Completed"),
                    new_value=_("Completed") if changed == "completed" else _("To do"),
                )

    should_update_resolution = new_status == Ticket.RESOLVED_STATUS or (
        new_status == Ticket.CLOSED_STATUS
        and (
            ticket.resolution is None
            or (old_status == Ticket.REOPENED_STATUS and bool(comment))
        )
    )
    if should_update_resolution:
        ticket.resolution = comment

    # ticket might have changed above, so we re-instantiate context with the
    # (possibly) updated ticket.
    context = safe_template_context(ticket)
    context.update(
        resolution=ticket.resolution,
        comment=f.comment,
    )

    messages_sent_to = set()
    try:
        messages_sent_to.add(user.email)
    except AttributeError:
        pass
    emailed_to = set()
    process_email_notifications_for_ticket_update(
        public,
        ticket,
        f,
        context,
        messages_sent_to,
        files,
        reassigned=reassigned,
        sent_to=emailed_to,
    )
    f.email_recipients = sorted(emailed_to)
    f.save()
    ticket.save()

    create_ticket_backlinks(ticket, f, user=user if is_helpdesk_staff(user) else None)

    # emit signal with followup when the ticket update is done
    # internally used for webhooks
    update_ticket_done.send(sender="update_ticket", followup=f)

    # auto subscribe user if enabled
    add_staff_subscription(user, ticket)
    return f
