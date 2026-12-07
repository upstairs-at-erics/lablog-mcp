from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("changelog", "0012_log_space_is_hidden"),
    ]

    operations = [
        migrations.AddField(
            model_name="category",
            name="description",
            field=models.TextField(blank=True),
        ),
    ]
