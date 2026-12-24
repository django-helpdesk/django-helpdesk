import json
from pathlib import Path

from django.core.management.color import no_style
from django.db import migrations, models
from django.db.models import F, Max, Value
from django.db.models.functions import Coalesce, Lower


FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "emailtemplate.json"
TEMPLATE_FIELDS = ("template_name", "locale", "subject", "heading", "plain_text", "html")


def reopened_templates():
    for entry in json.loads(FIXTURE.read_text(encoding="utf-8")):
        fields = entry["fields"]
        if fields["template_name"].startswith("reopened_"):
            yield {name: fields[name] for name in TEMPLATE_FIELDS}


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
    for fields in reopened_templates():
        if templates.filter(
            template_name__iexact=fields["template_name"], locale=fields["locale"]
        ).exists():
            continue
        templates.create(pk=next_id, **fields)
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
