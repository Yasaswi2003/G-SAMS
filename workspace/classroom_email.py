"""Department- and campus-scoped email deliveries for committed classroom actions."""
from collections import defaultdict

from django.conf import settings
from django.core.mail import get_connection, send_mail
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from usermanagement.models import EmployeeMaster, User, UserGroups
from .booking_workflow import role
from .models import ClassroomEmailDelivery


def faculty_departments(faculty_ids):
    from .class_utilization import GITAM_DATABASE

    ids = {str(value).strip() for value in faculty_ids if value}
    departments = {}
    users = User.objects.filter(Q(emp_id__in=ids) | Q(username__in=ids)).values_list('emp_id', 'username', 'dept_code')
    for employee_id, username, department in users:
        if department:
            departments.update({key: department for key in (employee_id, username) if key in ids})
    missing = ids - departments.keys()
    if missing:
        try:
            departments.update(EmployeeMaster.objects.using(GITAM_DATABASE).filter(
                empid__in=missing,
            ).values_list('empid', 'dept_code'))
        except DatabaseError:
            # Some timetable employees only exist in the external directory.
            pass
    return {key: (value or '').strip().casefold() for key, value in departments.items()}


def deliver(delivery_id, html_message=None):
    delivery = ClassroomEmailDelivery.objects.get(pk=delivery_id)
    try:
        sent = send_mail(delivery.subject, delivery.body, settings.EMAIL_HOST_USER or settings.DEFAULT_FROM_EMAIL,
                         [delivery.recipient], connection=get_connection(timeout=10), html_message=html_message)
    except Exception:
        sent = 0
    ClassroomEmailDelivery.objects.filter(pk=delivery_id).update(
        status='sent' if sent else 'failed', attempted_at=timezone.now(),
    )


def queue_email(event, kind, email, subject, body, *, html_message=None):
    if not email:
        return
    if settings.DEBUG:
        email = settings.CLASSROOM_TEST_EMAIL or email
    delivery, created = ClassroomEmailDelivery.objects.get_or_create(
        event=event, recipient=email.strip().casefold(),
        defaults={'notification_type': kind, 'subject': subject, 'body': body},
    )
    if created:
        transaction.on_commit(lambda: deliver(delivery.pk, html_message), robust=True)


def operational_email(event, kind, actor, reason, classes, *, rooms=(), timing=''):
    from .running_transfer import campus_code

    withdrawn = kind == 'transfer_withdrawal'
    transfer_notice = kind == 'transfer' or withdrawn
    departments = faculty_departments(item.get('faculty_id') for item in classes if not item.get('department'))
    recipients = defaultdict(list)
    assignments = UserGroups.objects.filter(group__name__in=('HOD', 'HOI'),
        is_block=False, user__is_active=True).exclude(user__email='').select_related('user', 'group')
    if not transfer_notice:
        assignments = assignments.filter(is_active=True)
    assignments = list(assignments)
    for item in classes:
        original = item.get('from_room') or item.get('room_key') or ''
        campus = campus_code(original.split('|')[0])
        department = (item.get('department') or departments.get(str(item.get('faculty_id', '')).strip(), '')).strip().casefold()
        for assignment in assignments:
            user = assignment.user
            if not user.campus or campus_code(user.campus) != campus:
                continue
            if assignment.group.name == 'HOD':
                if department and (user.dept_code or '').strip().casefold() != department:
                    continue
                if not department and not transfer_notice:
                    continue
            email = user.email.strip().casefold()
            if item not in recipients[email]:
                recipients[email].append(item)
    for assignment in assignments:
        user = assignment.user
        if assignment.group.name == 'HOI' and user.campus and any(
            campus_code(room.split('|')[0]) == campus_code(user.campus) for room in rooms
        ):
            recipients.setdefault(user.email.strip().casefold(), [])
    heading = 'Classroom Maintenance' if kind == 'maintenance' else 'Classroom Transfer'
    action = 'withdrawn' if withdrawn else 'confirmed'
    actor_role = 'Admin' if role(actor) == 'ADMIN' else 'DOI'
    now = timezone.now()
    timestamp = (timezone.localtime(now) if timezone.is_aware(now) else now).strftime('%d %b %Y %H:%M')
    for email, affected in recipients.items():
        details = []
        for item in affected:
            original = item.get('original') or item.get('room_key', '')
            destination = item.get('destination', '')
            lines = [
                f"Faculty: {item.get('faculty', '')} ({item.get('faculty_id', '')})",
                f"Subject: {item.get('subject', '')} ({item.get('subject_code', '')})",
                f"{'Restored' if withdrawn else 'Original'} classroom: {original}",
                f"{'Restored' if withdrawn else 'Original'} period: {item['date']} {item['start']} to {item['end']}",
            ]
            if destination:
                lines.extend([
                    f"{'Withdrawn destination' if withdrawn else 'Updated classroom'}: {destination}",
                    f"{'Withdrawn period' if withdrawn else 'Updated period'}: {item.get('new_date', item['date'])} "
                    f"{item.get('new_start', item['start'])} to {item.get('new_end', item['end'])}",
                ])
            details.append('\n'.join(lines))
        body = [f'{heading} {action} by {actor_role}.',
                f'Action by: {actor.get_full_name() or actor.username} ({actor.username}, {actor_role})',
                f'Action time: {timestamp}', f'Affected class periods: {len(affected)}']
        if reason:
            body.insert(1, f'Reason: {reason}')
        if rooms:
            body.extend(['Maintenance rooms: ' + ', '.join(rooms), timing])
        body.extend(details)
        subject = f'{heading} Withdrawn - Class Utilization' if withdrawn else f'{heading} Notification - Class Utilization'
        html_message = render_to_string('workspace/transfer_email.html', {
            'withdrawn': withdrawn, 'reason': reason, 'timestamp': timestamp,
            'actor_name': actor.get_full_name() or actor.username,
            'actor_id': actor.username, 'actor_role': actor_role, 'periods': affected,
        }) if transfer_notice else None
        queue_email(event, kind, email, subject, '\n\n'.join(body), html_message=html_message)


def transfer_email(transfer_id, actor, reason, periods):
    operational_email(f'transfer:{transfer_id}', 'transfer', actor, reason, periods)


def maintenance_email(record, actor, periods, catalog=None):
    rooms = list(record.rooms.values_list('room_key', flat=True))
    first = record.windows.order_by('date', 'start').first()
    timing = (f'Maintenance starts: {first.date} {first.start}\n' if first else '')
    last = record.windows.order_by('-date', '-end').first()
    completion = record.expected_completion or (f'{last.date} {last.end}' if last else '')
    timing += f'Expected completion: {completion}'
    if catalog:
        floors = sorted({str(catalog[key].get('floor_code') or 'Not recorded') for key in rooms if key in catalog})
        timing += '\nFloors: ' + ', '.join(floors)
    operational_email(f'maintenance:{record.pk}', 'maintenance', actor,
                      ', '.join(record.reasons) + (f'. {record.description}' if record.description else ''),
                      periods, rooms=rooms, timing=timing)
