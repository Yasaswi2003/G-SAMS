"""Department- and campus-scoped email deliveries for committed classroom actions."""
from collections import defaultdict
import logging
import threading

from django.conf import settings
from django.core.mail import get_connection, send_mail
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from usermanagement.models import EmployeeMaster, User, UserGroups
from GSAMS.database import app_database_transaction
from .booking_workflow import role
from .models import ClassroomEmailDelivery

logger = logging.getLogger(__name__)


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
    with app_database_transaction():
        delivery = ClassroomEmailDelivery.objects.get(pk=delivery_id)
    error = ''
    try:
        if not settings.EMAIL_HOST_USER or not settings.EMAIL_HOST_PASSWORD:
            raise RuntimeError('Email sender is not configured. Set GSAMS_EMAIL_HOST_USER and GSAMS_EMAIL_HOST_PASSWORD.')
        sent = send_mail(delivery.subject, delivery.body, settings.EMAIL_HOST_USER or settings.DEFAULT_FROM_EMAIL,
                         [delivery.recipient], connection=get_connection(timeout=10), html_message=html_message)
        if not sent:
            error = 'The email backend did not accept the message.'
    except Exception as exc:
        error = f'{type(exc).__name__}: {exc}'[:500]
        logger.error('Classroom email delivery %s failed: %s', delivery_id, error)
        sent = 0
    with app_database_transaction():
        ClassroomEmailDelivery.objects.filter(pk=delivery_id).update(
            status='sent' if sent else 'failed', attempted_at=timezone.now(), last_error='' if sent else error,
        )


class ClassroomEmailThread(threading.Thread):
    """Send one committed notification without holding up the DOI request."""

    def __init__(self, delivery_id, html_message=None):
        super().__init__(name=f'classroom-email-{delivery_id}', daemon=False)
        self.delivery_id = delivery_id
        self.html_message = html_message

    def run(self):
        close_old_connections()
        try:
            deliver(self.delivery_id, self.html_message)
        except Exception as exc:
            error = f'{type(exc).__name__}: {exc}'[:500]
            logger.exception('Classroom email thread %s crashed', self.delivery_id)
            with app_database_transaction():
                ClassroomEmailDelivery.objects.filter(pk=self.delivery_id).update(
                    status='failed', attempted_at=timezone.now(), last_error=error,
                )
        finally:
            close_old_connections()


def start_delivery_thread(delivery_id, html_message=None):
    try:
        ClassroomEmailThread(delivery_id, html_message).start()
    except Exception as exc:
        error = f'{type(exc).__name__}: {exc}'[:500]
        logger.exception('Could not start classroom email thread %s', delivery_id)
        ClassroomEmailDelivery.objects.filter(pk=delivery_id).update(
            status='failed', attempted_at=timezone.now(), last_error=error,
        )


def queue_email(event, kind, email, subject, body, *, html_message=None):
    if not email:
        return
    delivery, created = ClassroomEmailDelivery.objects.get_or_create(
        event=event, recipient=email.strip().casefold(),
        defaults={'notification_type': kind, 'subject': subject, 'body': body},
    )
    if created:
        transaction.on_commit(
            lambda delivery_id=delivery.pk, message=html_message: start_delivery_thread(delivery_id, message),
            robust=True,
        )


def queue_booking_email(booking, action, history_id=None, comment=''):
    """Send a clear submission/decision notice to the requester and faculty."""
    event = f'booking:{history_id or booking.pk}'
    if action == 'Submitted':
        subject = 'Classroom Booking Request Submitted - Class Utilization'
        intro = 'Your classroom booking request was submitted and is awaiting DOI review.'
    elif action == 'Confirmed':
        subject = 'Classroom Booking Confirmed - Class Utilization'
        intro = 'Your classroom booking is confirmed.'
    else:
        subject = f'Classroom Booking {action} - Class Utilization'
        intro = f'Your classroom booking request was {action.lower()}.'
    lines = [intro, f'Request #{booking.pk}: {booking.building_name} / {booking.room_code}',
             f'{booking.booking_date} from {booking.from_time} to {booking.to_time}',
             f'Subject: {booking.title or booking.purpose}']
    if comment:
        lines.append(f'Comment: {comment}')
    if action == 'Submitted':
        lines.append('You will receive another email when the request is reviewed.')
    recipients = {email.strip().casefold() for email in (booking.booked_by.email, booking.teacher_email) if email and email.strip()}
    for email in recipients:
        queue_email(event, 'booking', email, subject, '\n'.join(lines))


def operational_email(event, kind, actor, reason, classes, *, rooms=(), timing='', report_period=None):
    from .running_transfer import campus_code
    from .classroom_email_reports import create_report_link

    withdrawn = kind == 'transfer_withdrawal'
    transfer_notice = kind == 'transfer' or withdrawn
    departments = faculty_departments(item.get('faculty_id') for item in classes if not item.get('department'))
    recipients = defaultdict(list)
    assignments = list(UserGroups.objects.filter(
        group__name__in=('HOD', 'HOI'), is_active=True, is_block=False, user__is_active=True,
    ).select_related('user', 'group'))

    def recipient_email(assignment):
        configured = (settings.CLASSROOM_HOD_EMAIL if assignment.group.name == 'HOD'
                     else settings.CLASSROOM_HOI_EMAIL)
        return (configured or assignment.user.email).strip().casefold()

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
            email = recipient_email(assignment)
            if not email:
                continue
            if item not in recipients[email]:
                recipients[email].append(item)
    for assignment in assignments:
        user = assignment.user
        if assignment.group.name == 'HOI' and user.campus and any(
            campus_code(room.split('|')[0]) == campus_code(user.campus) for room in rooms
        ):
            email = recipient_email(assignment)
            if email:
                recipients.setdefault(email, [])
        if kind == 'maintenance' and assignment.group.name == 'HOD' and user.campus and any(
            campus_code(room.split('|')[0]) == campus_code(user.campus) for room in rooms
        ):
            email = recipient_email(assignment)
            if email:
                recipients.setdefault(email, [])
    maintenance_info = {}
    if kind == 'maintenance':
        maintenance_info = {**(report_period or {}), 'rooms': list(rooms), 'timing': timing}
    report_url = create_report_link(kind, classes, maintenance_info=maintenance_info)
    heading = 'Classroom Maintenance' if kind == 'maintenance' else 'Classroom Transfer'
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
        polite_action = ('placed the affected classroom(s) under maintenance' if kind == 'maintenance'
                         else ('withdrawn the classroom transfer' if withdrawn else 'transferred the class(es)'))
        body = [
            'Dear HOD/HOI,',
            f'Please be informed that the DOI has {polite_action}.',
            f'Affected class periods: {len(affected)}',
            f'Action by: {actor.get_full_name() or actor.username} ({actor.username}, {actor_role})',
            f'Action time: {timestamp}',
        ]
        if reason:
            body.append(f'Reason: {reason}')
        if rooms:
            body.append('Classroom(s) under maintenance: ' + ', '.join(rooms))
        if timing:
            body.append(timing)
        body.extend(details)
        body.extend([
            f'Detailed class and classroom information is available in the Excel report: {report_url}',
            'Thank you for your understanding and cooperation.',
            'Regards,',
            'G-SAMS Classroom Operations',
        ])
        subject = f'{heading} Notice - Class Utilization'
        html_message = render_to_string('workspace/transfer_email.html', {
            'withdrawn': withdrawn, 'kind': kind, 'reason': reason, 'timestamp': timestamp,
            'actor_name': actor.get_full_name() or actor.username,
            'actor_id': actor.username, 'actor_role': actor_role, 'periods': affected,
            'report_url': report_url, 'rooms': rooms, 'timing': timing,
        })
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
                      periods, rooms=rooms, timing=timing,
                      report_period={'from_date': record.start_date.isoformat(),
                                     'till_date': record.end_date.isoformat(),
                                     'reasons': list(record.reasons),
                                     'doi_name': actor.get_full_name() or actor.get_username(),
                                     'windows': [
                                         {'date': window.date.isoformat(),
                                          'start': window.start.strftime('%H:%M'),
                                          'end': window.end.strftime('%H:%M')}
                                         for window in record.windows.order_by('date', 'start')
                                     ]})
