from django.core.management.color import no_style
from django.db import migrations
from django.db.models import Max


TEMPLATE_TEXT = {
    "en": ("(Reopened)", "This ticket has been reopened."),
    "cs": ("(Znovu otevřeno)", "Tento ticket byl znovu otevřen."),
    "de": ("(Wieder geöffnet)", "Dieses Ticket wurde wieder geöffnet."),
    "es": ("(Reabierto)", "Este ticket se ha reabierto."),
    "fi": ("(Avattu uudelleen)", "Tämä palvelupyyntö on avattu uudelleen."),
    "fr": ("(Rouvert)", "Ce ticket a été rouvert."),
    "it": ("(Riaperto)", "Questo ticket è stato riaperto."),
    "pl": ("(Ponownie otwarte)", "To zgłoszenie zostało ponownie otwarte."),
    "ru": ("(Открыта повторно)", "Эта заявка была открыта повторно."),
    "zh": ("(已重新打开)", "此工单已重新打开。"),
}


def template_fields(role, locale):
    subject, notice = TEMPLATE_TEXT[locale or "en"]
    url = "ticket_url" if role == "submitter" else "staff_url"
    return {
        "subject": subject,
        "heading": notice,
        "plain_text": (
            "{{ ticket.ticket }}: {{ ticket.title }}\r\n\r\n"
            + notice
            + "\r\n\r\n{% if comment %}{{ comment }}\r\n\r\n{% endif %}"
            + "{{ ticket."
            + url
            + "|safe }}"
        ),
        "html": (
            "<p>"
            + notice
            + '</p>\n<p><a href="{{ ticket.'
            + url
            + '|safe }}">{{ ticket.ticket }}: {{ ticket.title }}</a></p>\n'
            + "{% if comment %}<blockquote>{{ comment }}</blockquote>{% endif %}"
        ),
    }


def add_reopened_templates(apps, schema_editor):
    EmailTemplate = apps.get_model("helpdesk", "EmailTemplate")
    templates = EmailTemplate.objects.using(schema_editor.connection.alias)
    # Earlier fixtures insert explicit IDs without resetting PostgreSQL sequences.
    next_id = (templates.aggregate(last_id=Max("pk"))["last_id"] or 0) + 1
    for locale in (*TEMPLATE_TEXT, None):
        for role in ("submitter", "owner", "cc"):
            name = f"reopened_{role}"
            if templates.filter(template_name__iexact=name, locale=locale).exists():
                continue
            templates.create(
                pk=next_id,
                template_name=name,
                locale=locale,
                **template_fields(role, locale),
            )
            next_id += 1
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        for sql in connection.ops.sequence_reset_sql(no_style(), [EmailTemplate]):
            cursor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [
        ("helpdesk", "0043_fix_on_delete_behaviour"),
    ]

    operations = [
        # Retain templates on rollback: administrators may have customized them.
        migrations.RunPython(add_reopened_templates, migrations.RunPython.noop),
    ]
