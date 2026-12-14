import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('workspace', '0041_timetablemaster_subject_type')]

    operations = [
        migrations.AddField(
            model_name='classroommaintenance',
            name='transfer',
            field=models.OneToOneField(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='linked_maintenance', to='workspace.classroomtransferrequest',
            ),
        ),
    ]
