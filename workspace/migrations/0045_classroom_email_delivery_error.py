from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('workspace', '0044_classroom_email_delivery'),
    ]

    operations = [
        migrations.AddField(
            model_name='classroomemaildelivery',
            name='last_error',
            field=models.CharField(blank=True, max_length=500),
        ),
    ]
