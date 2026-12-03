from django.db import migrations

from changelog.services.seed import seed


def forwards(apps, schema_editor):
    seed(apps.get_model("changelog", "Project"), apps.get_model("changelog", "Category"))


class Migration(migrations.Migration):
    dependencies = [("changelog", "0001_initial")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
