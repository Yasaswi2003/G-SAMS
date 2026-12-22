from django.db import migrations


def rename_hospitality_role(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    UserGroups = apps.get_model('usermanagement', 'UserGroups')

    for group in Group.objects.using(schema_editor.connection.alias).filter(name='DOI'):
        hospitality, _ = Group.objects.using(schema_editor.connection.alias).get_or_create(name='HOSPITALITY')
        UserGroups.objects.using(schema_editor.connection.alias).filter(group=group).update(group=hospitality)
        group.delete()

    Group.objects.using(schema_editor.connection.alias).get_or_create(name='HOSPITALITY')
    UserGroups.objects.using(schema_editor.connection.alias).filter(role='DOI').update(role='HOSPITALITY')

    ClassroomBooking = apps.get_model('workspace', 'ClassroomBooking')
    ClassroomBooking.objects.using(schema_editor.connection.alias).filter(
        booking_source='doi_request'
    ).update(booking_source='hospitality_request')
    ClassroomBooking.objects.using(schema_editor.connection.alias).filter(
        booking_source='doi_direct'
    ).update(booking_source='hospitality_direct')

    ClassroomTransfer = apps.get_model('workspace', 'ClassroomTransfer')
    ClassroomTransfer.objects.using(schema_editor.connection.alias).filter(
        transferred_by_role='DOI'
    ).update(transferred_by_role='HOSPITALITY')


def migrate_hospitality_role(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    UserGroups = apps.get_model('usermanagement', 'UserGroups')

    for group in Group.objects.using(schema_editor.connection.alias).filter(name='HOSPITALITY'):
        doi, _ = Group.objects.using(schema_editor.connection.alias).get_or_create(name='DOI')
        UserGroups.objects.using(schema_editor.connection.alias).filter(group=group).update(group=doi)
        group.delete()

    UserGroups.objects.using(schema_editor.connection.alias).filter(role='HOSPITALITY').update(role='DOI')
    ClassroomBooking = apps.get_model('workspace', 'ClassroomBooking')
    ClassroomBooking.objects.using(schema_editor.connection.alias).filter(
        booking_source='hospitality_request'
    ).update(booking_source='doi_request')
    ClassroomBooking.objects.using(schema_editor.connection.alias).filter(
        booking_source='hospitality_direct'
    ).update(booking_source='doi_direct')

    ClassroomTransfer = apps.get_model('workspace', 'ClassroomTransfer')
    ClassroomTransfer.objects.using(schema_editor.connection.alias).filter(
        transferred_by_role='HOSPITALITY'
    ).update(transferred_by_role='DOI')


class Migration(migrations.Migration):

    dependencies = [
        ('workspace', '0046_classroomemailreport'),
        ('auth', '0012_alter_user_first_name_max_length'),
        ('usermanagement', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(rename_hospitality_role, migrate_hospitality_role),
    ]
