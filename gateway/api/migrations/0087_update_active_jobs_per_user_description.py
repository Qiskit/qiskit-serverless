from django.db import migrations

# Config.add_defaults() only writes the description of a row it creates, so a row that already exists keeps
# the text it was created with. The scheduler no longer reads this limit, so the old text is wrong.
NAME = "gateway.limits.active_jobs_per_user"
OLD_DESCRIPTION = (
    "Most jobs one user can have queued or running. The gateway checks it at submit, and the "
    "scheduler uses it as the most Fleets jobs one user can have running. 0 blocks every submit."
)
NEW_DESCRIPTION = (
    "Most jobs one user can have queued or running. The gateway checks it at submit and refuses "
    "a job over it. 0 blocks every submit. How many of their Fleets jobs run at once is "
    "scheduler.limits.running_jobs_per_user."
)


def _replace(apps, old, new):
    """Replace only the exact text, so a description someone edited in the backoffice is kept."""
    Config = apps.get_model("api", "Config")
    Config.objects.filter(name=NAME, description=old).update(description=new)


def update_description(apps, schema_editor):
    _replace(apps, OLD_DESCRIPTION, NEW_DESCRIPTION)


def restore_description(apps, schema_editor):
    _replace(apps, NEW_DESCRIPTION, OLD_DESCRIPTION)


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0086_blockedinstance"),
    ]

    operations = [
        migrations.RunPython(update_description, restore_description),
    ]
