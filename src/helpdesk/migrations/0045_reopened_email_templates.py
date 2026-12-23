from django.core.management.color import no_style
from django.db import migrations, models
from django.db.models import F, Max, Value
from django.db.models.functions import Coalesce, Lower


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


def rename_duplicate_templates(apps, schema_editor):
    EmailTemplate = apps.get_model("helpdesk", "EmailTemplate")
    templates = EmailTemplate.objects.using(schema_editor.connection.alias)
    seen = set()
    rows = (
        templates.annotate(
            name_key=Lower("template_name"), locale_key=Coalesce("locale", Value(""))
        )
        .order_by(F("locale").asc(nulls_first=True), "pk")
        .values_list("pk", "template_name", "name_key", "locale_key")
    )
    for pk, name, name_key, locale_key in list(rows):
        if (name_key, locale_key) in seen:
            suffix = f" (duplicate {pk})"
            templates.filter(pk=pk).update(
                template_name=name[: 100 - len(suffix)] + suffix
            )
        seen.add((name_key, locale_key))
    # Locale-less templates are looked up by NULL.
    templates.filter(locale="").update(locale=None)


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
        ("helpdesk", "0044_kbcategory_description_optional"),
    ]

    operations = [
        migrations.RunPython(rename_duplicate_templates, migrations.RunPython.noop),
        # Retain templates on rollback: administrators may have customized them.
        migrations.RunPython(add_reopened_templates, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="emailtemplate",
            constraint=models.UniqueConstraint(
                Lower("template_name"),
                Coalesce("locale", Value("")),
                name="helpdesk_emailtemplate_natural_key",
                violation_error_message="An e-mail template with this name and locale already exists.",
            ),
        ),
    ]
