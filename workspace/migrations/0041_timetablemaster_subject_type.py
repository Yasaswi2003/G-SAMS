from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('workspace', '0040_transfer_destination_schedule')]

    operations = [
        migrations.AddField(
            model_name='timetablemaster',
            name='subject_type',
            field=models.CharField(max_length=50, null=True),
        ),
    ]
