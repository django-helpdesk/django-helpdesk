from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("helpdesk", "0043_fix_on_delete_behaviour"),
    ]

    operations = [
        migrations.AlterField(
            model_name="kbcategory",
            name="description",
            field=models.TextField(blank=True, verbose_name="Description"),
        ),
    ]
