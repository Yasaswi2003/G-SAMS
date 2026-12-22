"""Department- and campus-scoped email deliveries for committed classroom actions."""
from collections import defaultdict
import logging
import threading

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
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


def deliver(delivery_id, html_message=None, attachment=None):
    with app_database_transaction():
        delivery = ClassroomEmailDelivery.objects.get(pk=delivery_id)
    error = ''
    try:
        if not settings.EMAIL_HOST_USER or not settings.EMAIL_HOST_PASSWORD:
            raise RuntimeError('Email sender is not configured. Set GSAMS_EMAIL_HOST_USER and GSAMS_EMAIL_HOST_PASSWORD.')
        message = EmailMultiAlternatives(
            delivery.subject,
            delivery.body,
            settings.EMAIL_HOST_USER or settings.DEFAULT_FROM_EMAIL,
            [delivery.recipient],
            connection=get_connection(timeout=10),
        )
        if html_message:
            message.attach_alternative(html_message, 'text/html')
        if attachment:
            message.attach(attachment['filename'], attachment['content'], attachment['mime'])
        sent = message.send()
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
    """Send one committed notification without holding up the HOSPITALITY request."""

    def __init__(self, delivery_id, html_message=None, attachment=None):
        super().__init__(name=f'classroom-email-{delivery_id}', daemon=False)
        self.delivery_id = delivery_id
        self.html_message = html_message
        self.attachment = attachment

    def run(self):
        close_old_connections()
        try:
            deliver(self.delivery_id, self.html_message, self.attachment)
        except Exception as exc:
            error = f'{type(exc).__name__}: {exc}'[:500]
            logger.exception('Classroom email thread %s crashed', self.delivery_id)
            with app_database_transaction():
                ClassroomEmailDelivery.objects.filter(pk=self.delivery_id).update(
                    status='failed', attempted_at=timezone.now(), last_error=error,
                )
        finally:
            close_old_connections()


def start_delivery_thread(delivery_id, html_message=None, attachment=None):
    try:
        ClassroomEmailThread(delivery_id, html_message, attachment).start()
    except Exception as exc:
        error = f'{type(exc).__name__}: {exc}'[:500]
        logger.exception('Could not start classroom email thread %s', delivery_id)
        ClassroomEmailDelivery.objects.filter(pk=delivery_id).update(
            status='failed', attempted_at=timezone.now(), last_error=error,
        )


def queue_email(event, kind, email, subject, body, *, html_message=None, attachment=None):
    if not email:
        return
    delivery, created = ClassroomEmailDelivery.objects.get_or_create(
        event=event, recipient=email.strip().casefold(),
        defaults={'notification_type': kind, 'subject': subject, 'body': body},
    )
    if created:
        transaction.on_commit(
            lambda delivery_id=delivery.pk, message=html_message, file=attachment:
            start_delivery_thread(delivery_id, message, file),
            robust=True,
        )


def queue_booking_email(booking, action, history_id=None, comment=''):
    """Send submission and decision notices using the classroom booking notification matrix."""
    event = f'booking:{history_id or booking.pk}'
    try:
        from .class_utilization import _load_room_catalog
        rooms, by_key, _ = _load_room_catalog()
    except Exception:
        rooms, by_key = [], {}
    room = by_key.get(booking.room_key)
    floor = room.get('floor_code', '') if room else ''
    if not floor:
        floor = 'Not recorded'
    capacity = room.get('capacity') if room else None
    if capacity in (None, ''):
        capacity = 'Not recorded'
    requester = booking.booked_by
    hod_name = requester.get_full_name() or requester.username
    employee_id = requester.emp_id or requester.username
    requester_department = booking.requester_department or requester.dept_code or 'Not recorded'
    campus = booking.campus_code or booking.requester_campus
    campus_label = str(campus or '').strip().upper()
    request_url = settings.CLASSROOM_PUBLIC_BASE_URL.rstrip('/') + reverse(
        'classroom_requests',
    ) + '?booking_id=' + str(booking.pk)
    details = [
        f'Booking Request ID: {booking.pk}',
        f'Requested By: {hod_name}',
        f'Employee ID: {employee_id}',
        f'Department: {requester_department}',
        f'Campus: {campus}',
        f'Building: {booking.building_name}',
        f'Floor: {floor}',
        f'Classroom: {booking.room_code}',
        f'Booking Date: {booking.booking_date}',
        f'Starting Time: {booking.from_time}',
        f'Ending Time: {booking.to_time}',
        f'Duration: {booking.duration_hours} hour(s)',
        f'Subject Code: {booking.subject_code or "Not provided"}',
        f'Subject Name: {booking.subject_name or booking.title or "Not provided"}',
        f'Purpose: {booking.purpose}',
        f'Submitted On: {booking.created_at.strftime("%d %b %Y %H:%M")}',
    ]
    if booking.teacher_id:
        details.append(f'Faculty Employee ID: {booking.teacher_id}')
    if comment:
        details.append(f'Remarks: {comment}')

    requester_recipients = {
        email.strip().casefold()
        for email in (booking.booked_by.email,)
        if email and email.strip()
    }

    context = {
        'action': action,
        'booking': booking,
        'request_url': request_url,
        'hod_name': hod_name,
        'hoi_name': 'the concerned HOI',
        'employee_id': employee_id,
        'department': requester_department,
        'campus': campus,
        'floor': floor,
        'capacity': capacity,
        'subject_code': booking.subject_code or '',
        'subject_name': booking.subject_name or booking.title,
        'remarks': comment,
        'submitted_on': booking.created_at,
    }
    if action == 'Changes Requested':
        campus_key_value = campus_label.casefold()
        department_key = requester_department.strip().casefold()
        hoi_names = []
        for assignment in UserGroups.objects.filter(
            group__name='HOI',
            is_active=True,
            is_block=False,
            user__is_active=True,
        ).select_related('user'):
            user = assignment.user
            user_campus = (user.campus or '').strip().casefold()
            user_department = (user.dept_code or '').strip().casefold()
            if campus_key_value and user_campus and user_campus != campus_key_value:
                continue
            if department_key not in ('', 'not recorded') and user_department and user_department != department_key:
                continue
            name = user.get_full_name() or user.username
            if name not in hoi_names:
                hoi_names.append(name)
        context['hoi_name'] = ' and '.join(hoi_names) if hoi_names else 'concerned HOI'
    from .classroom_email_reports import create_booking_report_link, booking_workbook
    report_url = create_booking_report_link(booking, floor=floor, status=action)
    booking_date = getattr(booking.booking_date, 'strftime', None)
    date_text = booking_date('%d %b %Y') if booking_date else str(booking.booking_date)
    from_time = getattr(booking.from_time, 'strftime', None)
    start_text = from_time('%I:%M %p') if from_time else str(booking.from_time)
    to_time = getattr(booking.to_time, 'strftime', None)
    end_text = to_time('%I:%M %p') if to_time else str(booking.to_time)
    context['report_url'] = report_url
    context['booking_summary'] = (
        f'The class has been booked in {booking.building_name or "the recorded building"}, '
        f'floor {floor}, room {booking.room_code or "not recorded"}, '
        f'on {date_text} from {start_text} to {end_text}.'
    )
    html_message = render_to_string('workspace/booking_email.html', context)
    attachment = {
        'filename': f'classroom-booking-{booking.pk}.xlsx',
        'content': booking_workbook(booking, floor=floor, status=action),
        'mime': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    }

    if action in ('Submitted', 'Resubmitted'):
        hospitality_body = '\n'.join([
            'A new or resubmitted HOD classroom booking request requires your review.',
            *details,
            'Please open Classroom Requests, review the information, and approve or reject the request.',
            f'View Booking Request: {request_url}',
        ])
        hospitality_assignments = UserGroups.objects.filter(
            group__name='HOSPITALITY',
            is_active=True,
            is_block=False,
            user__is_active=True,
        ).select_related('user')
        campus = (booking.campus_code or booking.requester_campus or '').strip().casefold()
        hospitality_recipients = set()
        for assignment in hospitality_assignments:
            user_campus = (assignment.user.campus or '').strip().casefold()
            if campus and user_campus and user_campus != campus:
                continue
            if assignment.user.email:
                hospitality_recipients.add(assignment.user.email.strip().casefold())
        for email in hospitality_recipients:
            subject = (
                f'New Classroom Booking Request – {campus_label} – {booking.room_code}'
                if action == 'Submitted'
                else f'Resubmitted Classroom Booking Request – {campus_label} – {booking.room_code}'
            )
            queue_email(event, 'booking', email,
                        subject, hospitality_body, html_message=html_message,
                        attachment=attachment)
        return

    if action in ('Approved', 'Confirmed'):
        subject = f'Classroom Booking Approved – {campus} – {booking.room_code}'
        status_intro = 'Your classroom booking request has been approved by Hospitality.'
    elif action == 'Changes Requested':
        subject = f'Action Required: Changes Requested for Classroom Booking – {booking.pk}'
        status_intro = 'Hospitality has reviewed the classroom booking request and requested changes.'
    elif action == 'Rejected':
        subject = f'Classroom Booking Rejected – {booking.pk}'
        status_intro = 'Your classroom booking request has been rejected by Hospitality.'
    elif action == 'Withdrawn':
        subject = f'Classroom Booking Withdrawn – {booking.pk}'
        status_intro = 'Your classroom booking request has been withdrawn by Hospitality.'
    else:
        subject = f'Classroom Booking {action} – {booking.pk}'
        status_intro = f'Your classroom booking request was {action.lower()}.'

    decision_body = '\n'.join([status_intro, *details,
                               f'View Booking Request: {request_url}'])
    for email in requester_recipients:
        queue_email(event, 'booking', email, subject, decision_body, html_message=html_message,
                    attachment=attachment)

    if action in ('Approved', 'Confirmed') and booking.booking_source in (
        'admin_direct', 'hoi_direct', 'hod_direct', 'hospitality_direct',
    ):
        monitoring_recipients = set()
        campus_key_value = campus.strip().casefold()
        department_key = requester_department.strip().casefold()
        assignments = UserGroups.objects.filter(
            group__name__in=('HOD', 'HOI'),
            is_active=True,
            is_block=False,
            user__is_active=True,
        ).select_related('user', 'group')
        for assignment in assignments:
            user = assignment.user
            user_campus = (user.campus or '').strip().casefold()
            if campus_key_value and user_campus and user_campus != campus_key_value:
                continue
            if assignment.group.name == 'HOD':
                user_department = (user.dept_code or '').strip().casefold()
                if department_key not in ('', 'not recorded') and user_department and user_department != department_key:
                    continue
            if user.email:
                monitoring_recipients.add(user.email.strip().casefold())
        for email in monitoring_recipients:
            queue_email(event, 'booking', email, subject, decision_body,
                        html_message=html_message, attachment=attachment)

    if action == 'Changes Requested':
        hoi_assignments = UserGroups.objects.filter(
            group__name='HOI',
            is_active=True,
            is_block=False,
            user__is_active=True,
        ).select_related('user')
        campus_key_value = campus.strip().casefold()
        department_key = requester_department.strip().casefold()
        hoi_recipients = set()
        for assignment in hoi_assignments:
            user = assignment.user
            user_campus = (user.campus or '').strip().casefold()
            user_department = (user.dept_code or '').strip().casefold()
            if campus_key_value and user_campus and user_campus != campus_key_value:
                continue
            if department_key not in ('', 'not recorded') and user_department and user_department != department_key:
                continue
            if user.email:
                hoi_recipients.add(user.email.strip().casefold())
        for email in hoi_recipients:
            queue_email(event, 'booking', email, subject, decision_body, html_message=html_message,
                        attachment=attachment)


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
    actor_role = 'Admin' if role(actor) == 'ADMIN' else 'HOSPITALITY'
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
            f'Please be informed that the HOSPITALITY has {polite_action}.',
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
                                     'hospitality_name': actor.get_full_name() or actor.get_username(),
                                     'windows': [
                                         {'date': window.date.isoformat(),
                                          'start': window.start.strftime('%H:%M'),
                                          'end': window.end.strftime('%H:%M')}
                                         for window in record.windows.order_by('date', 'start')
                                     ]})
