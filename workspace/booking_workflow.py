"""Scoped classroom requests and audited, serialized booking transitions."""
import json
from datetime import date, datetime, timedelta
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from usermanagement.models import UserGroups
from .models import ClassroomBooking as Booking, ClassroomBookingHistory as History, ClassroomBookingLock

DIRECT_BOOKING_SOURCES = {"ADMIN": "admin_direct", "HOI": "hoi_direct", "HOD": "hod_direct", "HOSPITALITY": "hospitality_direct"}
CLASSROOM_OPERATOR_ROLES = frozenset(('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY'))
CAMPUS_ALIASES = {'VIZAG': 'VSP', 'VISAKHAPATNAM': 'VSP', 'HYDERABAD': 'HYD',
                  'BENGALURU': 'BLR', 'BANGALORE': 'BLR'}


def campus_key(value):
    campus = str(value or '').strip().upper()
    return CAMPUS_ALIASES.get(campus, campus)


def can_book_directly(user, active_role):
    return active_role in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY')


def can_request_booking(user, active_role):
    return active_role in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOD')


class BookingConflict(ValueError):
    """A real room/time clash, distinct from invalid form or permission errors."""
    def __init__(self, booking):
        self.status = booking.status
        self.availability = 'hold' if booking.status == 'pending' else 'booked'
        self.day = booking.booking_date.isoformat()
        self.start = booking.from_time.strftime('%H:%M')
        self.end = booking.to_time.strftime('%H:%M')
        super().__init__(
            'Classroom unavailable! An existing ' + booking.management_status_label +
            ' request overlaps from ' + booking.from_time.strftime('%I:%M %p') +
            ' to ' + booking.to_time.strftime('%I:%M %p') +
            '. Please select another time slot or classroom.')

    def response(self):
        # Do not disclose the other faculty member's identity or booking details.
        return JsonResponse({'error': str(self), 'code': 'booking_conflict',
                             'conflict': {'status': self.status, 'availability': self.availability,
                                          'date': self.day, 'start': self.start, 'end': self.end},
                             'available': False}, status=400)


def role(user):
    if not user.is_authenticated or not user.is_active:
        return ''
    names = set(UserGroups.objects.filter(user=user, is_active=True, is_block=False).values_list('group__name', flat=True))
    # Legacy ADMIN + HOD assignments represent the Campus Admin's dual role.
    if 'ADMIN' in names and 'HOD' in names:
        selected = 'CAMPUS_ADMIN'
    else:
        selected = next(iter(names)) if len(names) == 1 else ''
    return 'TEACHER' if selected == 'STAFF' else selected


def visible(user, active_role=None):
    r = active_role or role(user)
    qs = Booking.objects.filter(is_active=True).select_related('booked_by', 'reviewed_by', 'confirmed_by', 'admin_decided_by').prefetch_related('history__performed_by','change_requests__reviewed_by')
    if r in ('ADMIN', 'CAMPUS_ADMIN') and user.campus:
        return qs.filter(campus_code__iexact=user.campus.strip())
    if r == 'HOSPITALITY':
        if user.campus:
            campus = campus_key(user.campus)
            campus_codes = [campus, *[alias for alias, key in CAMPUS_ALIASES.items() if key == campus]]
            campus_scope = Q()
            for campus_code in campus_codes:
                campus_scope |= Q(campus_code__iexact=campus_code)
            # A HOSPITALITY reviews HOD requests for the assigned campus across departments.
            return qs.filter(campus_scope)
        return qs.none()
    if r == 'HOI' and user.campus:
        return qs.filter(campus_code__iexact=user.campus.strip())
    if r == 'HOD' and user.campus:
        campus = campus_key(user.campus)
        campus_codes = [campus, *[alias for alias, key in CAMPUS_ALIASES.items() if key == campus]]
        scope = Q(booked_by=user, campus_code__in=campus_codes)
        # Direct bookings are campus-wide for HOD review; faculty requests are
        # scoped to the room's campus and the HOD's department.
        if user.dept_code:
            scope |= Q(requester_department__iexact=user.dept_code.strip(), campus_code__in=campus_codes)
            # Older rows used the requester's profile campus instead of the
            # classroom campus. Keep those visible during the migration period.
            requester_campuses = [campus, *[alias for alias, key in CAMPUS_ALIASES.items() if key == campus]]
            scope |= Q(requester_department__iexact=user.dept_code.strip(), requester_campus__in=requester_campuses)
        return qs.filter(scope)
    return qs.none()


def audit(booking, user, r, action, previous='', comments=''):
    snapshot = {'campus': booking.campus_code, 'building': booking.building_name, 'room': booking.room_key or booking.room_code, 'date': str(booking.booking_date), 'start': str(booking.from_time), 'end': str(booking.to_time), 'purpose': booking.purpose}
    comments = comments + '\n' + json.dumps({'booking': snapshot})
    entry = History.objects.create(booking=booking, performed_by=user, user_role=r, action=action,
                           previous_status=previous, new_status=booking.status, comments=comments)
    from .booking_notifications import notify_event
    notify_event(entry)
    return entry


def lock_bookings():
    # UPDATE is intentionally the first DB statement inside the transaction.
    # SQLite serializes writers; a second writer waits or fails without committing.
    if ClassroomBookingLock.objects.filter(pk=1).update(version=F('version') + 1) != 1:
        raise DatabaseError('Booking mutex missing; run migrations.')


def slot(data, existing=None, reserve_pending=True, *, allowed_campus=None):
    from . import class_utilization as cu
    rooms, by_key, aliases = cu._load_room_catalog()
    key = data.get('room_key') or (existing.room_key if existing else '')
    room = by_key.get(key)
    if room is None and existing and not data.get('room_key'):
        matches = [r for r in rooms if cu._normalise(r['campus']) == cu._normalise(existing.campus_code)
                   and cu._normalise(r['room_code']) == cu._normalise(existing.room_code)
                   and cu._normalise(existing.building_name) in {cu._normalise(r['building']), cu._normalise(r['building_code'])}]
        room = matches[0] if len(matches) == 1 else None
    if room is None:
        raise ValueError('Select a valid active classroom.')
    if allowed_campus is not None and campus_key(room["campus"]) != campus_key(allowed_campus):
        raise PermissionDenied("You can only book classrooms on your assigned campus.")
    for field, expected in [('campus', room['campus']), ('building', room['building_key'])]:
        if data.get(field) and cu._normalise(data[field]) != cu._normalise(expected):
            raise ValueError('Campus, building and room must match.')
    if room.get('maintenance'):
        raise ValueError('This classroom is under maintenance. Select another classroom.')
    day = date.fromisoformat(data.get('booking_date') or (existing.booking_date.isoformat() if existing else ''))
    start = datetime.strptime(data.get('from_time') or (existing.from_time.strftime('%H:%M') if existing else ''), '%H:%M').time()
    if data.get('to_time'):
        end = datetime.strptime(data['to_time'], '%H:%M').time()
    elif data.get('duration_hours'):
        end_dt = datetime.combine(day, start) + timedelta(hours=int(data['duration_hours']))
        if end_dt.date() != day:
            raise ValueError('Bookings must end on the same day.')
        end = end_dt.time()
    elif existing:
        end = existing.to_time
    else:
        raise ValueError('Select an end time.')
    if day < date.today() or start >= end:
        raise ValueError('Choose a future date and an end time after the start time.')
    from .holidays import closures_on
    holidays = closures_on(day, room['campus'])
    if holidays:
        raise ValueError('This campus is closed for ' + ', '.join(item['name'] for item in holidays) + '. Choose a working date.')
    from .classroom_maintenance import local_now, maintenance_blocks
    now = local_now()
    if (day, end) <= (now.date(), now.time()):
        raise ValueError('Choose a booking period that has not ended.')
    if maintenance_blocks(room['key'], day, start, end):
        raise ValueError('Classroom unavailable! This classroom is under maintenance during the selected time.')
    closing_hour = 22 if existing and (existing.status == 'changes_requested' or existing.to_time > datetime.strptime('16:00','%H:%M').time()) else 16
    if start.hour < 8 or end.hour > closing_hour or (end.hour == closing_hour and (end.minute or end.second)):
        raise ValueError('Bookings must be within 08:00 and '+str(closing_hour)+':00.')
    minutes = cu._minutes(end) - cu._minutes(start)
    if minutes > 8 * 60:
        raise ValueError('Choose a booking duration of 1 to 8 hours.')
    if (existing is None or data.get('from_time') or data.get('to_time') or data.get('duration_hours')) and minutes % 60:
        raise ValueError('Choose a booking duration in whole hours.')
    if data.get('duration_hours'):
        duration = int(data['duration_hours'])
        if not 1 <= duration <= 8 or cu._minutes(end) - cu._minutes(start) != duration * 60:
            raise ValueError('Duration and ending time do not match. Choose 1 to 8 hours.')
    semester = cu.get_current_semester(day)
    # Do not silently fall back to a different term when checking availability.
    if semester not in cu._load_semester_choices():
        raise ValueError('Timetable data for this academic term is unavailable.')
    schedules = cu._load_timetable(
        semester, by_key, aliases, room_key=room['key'], occupancy_only=True, week_start=day)
    for row in schedules:
        matching = row['room_key'] == room['key']
        # Unresolved master rows are conservatively treated as occupied if their room alias matches.
        if not row['room_key']:
            matching = cu._normalise(row['campus']) == cu._normalise(room['campus']) and cu._normalise(row['room_code']) in {
                alias[1] for alias, keys in aliases.items() if room['key'] in keys}
        if matching and row['weekday'] == cu.DAYS[day.weekday()] and row['start_minutes'] < cu._minutes(end) and row['end_minutes'] > cu._minutes(start):
            raise ValueError('Classroom unavailable! A scheduled class occupies ' + _clock(row['start_minutes']) + ' to ' + _clock(row['end_minutes']) + '. Please select another time slot or classroom.')
    conflicts = Booking.objects.filter(is_active=True, status__in=['pending', 'hod_approved', 'confirmed'] if reserve_pending else ['hod_approved', 'confirmed'], booking_date=day,
        campus_code__iexact=room['campus'], room_code__iexact=room['room_code'],
        from_time__lt=end, to_time__gt=start).filter(Q(room_key=room['key']) | Q(building_name__iexact=room['building']) | Q(building_name__iexact=room['building_code']))
    if existing:
        conflicts = conflicts.exclude(pk=existing.pk)
    conflict = conflicts.order_by('from_time').first()
    if conflict:
        raise BookingConflict(conflict)
    return room, day, start, end, semester


def _clock(minutes):
    return datetime.strptime(f'{minutes // 60:02d}:{minutes % 60:02d}', '%H:%M').strftime('%I:%M %p')


def apply_slot(booking, values):
    room, day, start, end, semester = values
    booking.room_key = room['key']
    booking.campus_code = room['campus']
    booking.building_name = room['building']
    booking.room_code = room['room_code']
    booking.booking_date, booking.from_time, booking.to_time = day, start, end
    booking.semester_flag = semester
    booking.duration_hours = max(1, int((datetime.combine(day, end) - datetime.combine(day, start)).total_seconds() / 3600))


@login_required
@require_POST
def book_classroom(request):
    r = role(request.user)
    if not can_request_booking(request.user, r):
        return JsonResponse({'error': 'Your role cannot create classroom bookings.'}, status=403)
    purpose = request.POST.get('purpose', '').strip()
    if not purpose:
        return JsonResponse({'error': 'Booking purpose is required.'}, status=400)
    try:
        faculty_id = request.POST.get('faculty_id', '').strip()
        faculty = {}
        if faculty_id:
            from .classroom_transfer import faculty_details

            faculty = faculty_details(faculty_id)
            if r == 'HOD' and (not request.user.dept_code or
                    faculty['department_code'].strip().casefold() != request.user.dept_code.strip().casefold()):
                raise PermissionDenied('Select a faculty member in your department.')
        with transaction.atomic():
            lock_bookings()
            direct = can_book_directly(request.user, r)
            values = slot(request.POST, reserve_pending=True, allowed_campus=None if r == 'HOSPITALITY' else request.user.campus)
            if r == 'HOSPITALITY' and faculty and faculty.get('department_code') and faculty['department_code'].strip().casefold() != (request.user.dept_code or '').strip().casefold():
                raise PermissionDenied('Select a faculty member in your department.')
            if faculty and faculty.get('department_code'):
                department = faculty['department_code']
            else:
                department = request.user.dept_code or ''
            booking = Booking(booked_by=request.user, purpose=purpose,
                title=request.POST.get('subject_name', '').strip()[:150] or purpose[:150],
                subject_code=request.POST.get('subject_code', '').strip()[:50],
                subject_name=request.POST.get('subject_name', '').strip()[:150],
                details=request.POST.get('details', '').strip(),
                teacher_name=faculty.get('name') or request.user.get_full_name() or request.user.username,
                teacher_id=faculty.get('id') or request.user.emp_id or request.user.username,
                teacher_email=faculty.get('email') if faculty else request.user.email,
                requester_department=department,
                requester_campus=values[0]['campus'],
                status='confirmed' if direct else 'pending',
                booking_source=(DIRECT_BOOKING_SOURCES.get(r, 'admin_direct') if direct else
                                'hod_request'))
            apply_slot(booking, values)
            if direct:
                booking.confirmed_by, booking.confirmed_at = request.user, timezone.now()
            booking.save()
            event = 'Confirmed' if direct else 'Submitted'
            audit(booking, request.user, r, event, comments=purpose)
            from .classroom_email import queue_booking_email
            queue_booking_email(booking, event)
    except PermissionDenied as exc:
        return JsonResponse({'error': str(exc)}, status=403)
    except BookingConflict as exc:
        return exc.response()
    except (ValueError, TypeError) as exc:
        return JsonResponse({'error': str(exc), **({'code':'slot_unavailable'} if str(exc).startswith(('Classroom unavailable!','This campus is closed for ','You already have an overlapping classroom')) else {})}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'Booking data could not be verified or is busy. Please retry.'}, status=503)
    return JsonResponse({
        'message': booking.management_status_label, 'booking_id': booking.pk, 'status': booking.status,
        'booking': {**booking_snapshot(booking), 'title': booking.title},
    }, status=201)


@login_required
@require_GET
def availability(request):
    r = role(request.user)
    if not can_request_booking(request.user, r):
        return JsonResponse({'error': 'Permission denied.'}, status=403)
    try:
        room, day, start, end, _ = slot(request.GET, reserve_pending=False, allowed_campus=None if r == 'HOSPITALITY' else request.user.campus)
        return JsonResponse({'available': True, 'capacity': room['capacity'], 'message': 'Available. Availability is checked again on submission and confirmation.'})
    except PermissionDenied as exc:
        return JsonResponse({'error': str(exc)}, status=403)
    except BookingConflict as exc:
        return exc.response()
    except (ValueError, TypeError) as exc:
        return JsonResponse({'available': False, 'error': str(exc), **({'code':'slot_unavailable'} if str(exc).startswith(('Classroom unavailable!','This campus is closed for ','You already have an overlapping classroom')) else {})}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'Master data unavailable. Please retry.'}, status=503)


def booking_snapshot(booking):
    return {'campus':booking.campus_code,'building':booking.building_name,'room':booking.room_key or booking.room_code,'date':str(booking.booking_date),'start':str(booking.from_time),'end':str(booking.to_time),'purpose':booking.purpose}


def faculty_conflict(user,values,exclude=None):
    qs=Booking.objects.filter(booked_by=user,booking_date=values[1],from_time__lt=values[3],to_time__gt=values[2],status__in=['pending','hod_approved','confirmed'],is_active=True)
    if exclude:qs=qs.exclude(pk=exclude)
    conflict=qs.order_by('from_time','pk').first()
    if conflict:
        raise ValueError('You already have an overlapping classroom request or booking: Request #'+str(conflict.pk)+
            ' ('+conflict.get_status_display()+'), '+conflict.building_name+' / '+conflict.room_code+
            ' on '+conflict.booking_date.strftime('%d %b %Y')+', '+conflict.from_time.strftime('%H:%M')+
            ' - '+conflict.to_time.strftime('%H:%M')+'. This room may be free, but your requests cannot overlap. Choose another time or withdraw your other eligible request.')


def reset_reviews(booking):
    booking.reviewed_by=None;booking.reviewed_at=None;booking.review_comment=''
    booking.admin_decided_by=None;booking.admin_decided_at=None;booking.admin_comment=''
    booking.confirmed_by=None;booking.confirmed_at=None


@login_required
@require_POST
def review_classroom_booking(request):
    active_role = role(request.user)
    if active_role not in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOD'):
        return JsonResponse({'error': 'Your role cannot review classroom requests.'}, status=403)
    action = request.POST.get('action', '')
    allowed = {'approve', 'reject', 'request_changes'}
    if active_role in ('ADMIN', 'CAMPUS_ADMIN'):
        allowed.update({'confirm', 'withdraw'})
    elif active_role == 'HOSPITALITY':
        # The request list's confirmation control also submits "confirm".
        # HOSPITALITY may confirm only HOD requests, never HOSPITALITY/Admin requests.
        allowed.update({'confirm', 'withdraw'})
    elif active_role == 'HOD':
        allowed.update({'edit', 'withdraw'})
    if action not in allowed:
        return JsonResponse({'error': 'This action is not permitted.'}, status=403)
    comment = request.POST.get('comment', '').strip()
    if action in ('reject', 'request_changes', 'withdraw') and not comment:
        return JsonResponse({'error': 'A reason or comment is required.'}, status=400)
    booking_id = request.POST.get('booking_id', '')
    if not booking_id.isdigit():
        return JsonResponse({'error': 'Booking not found.'}, status=404)
    try:
        with transaction.atomic():
            lock_bookings()
            booking = visible(request.user, active_role).filter(pk=booking_id).first()
            if booking is None:
                return JsonResponse({'error': 'Booking not found within your access.'}, status=404)
            if active_role == 'HOSPITALITY' and action == 'confirm' and booking.booking_source != 'hod_request':
                return JsonResponse({'error': 'HOSPITALITY can confirm HOD classroom requests only.'}, status=403)
            revision = request.POST.get('expected_revision')
            if revision and revision != booking.modified_at.isoformat():
                return JsonResponse({'error': 'This request changed. Refresh the list and try again.'}, status=409)
            if booking.booked_by_id == request.user.pk and action not in ('withdraw',):
                return JsonResponse({'error': 'You cannot review your own request.'}, status=403)
            if booking.booking_source in ('hospitality_request', 'admin_request') and active_role not in ('ADMIN', 'CAMPUS_ADMIN') and action != 'withdraw':
                return JsonResponse({'error': 'This booking requires review by an Admin or Campus Admin.'}, status=403)
            if booking.booking_source == 'admin_request' and active_role not in ('ADMIN', 'CAMPUS_ADMIN'):
                return JsonResponse({'error': 'Only an Admin or Campus Admin can manage this booking request.'}, status=403)
            if booking.booking_source == 'hospitality_request' and active_role in ('ADMIN', 'CAMPUS_ADMIN') and booking.booked_by_id == request.user.pk:
                return JsonResponse({'error': 'Another Admin or Campus Admin must review this HOSPITALITY booking.'}, status=403)
            if booking.booking_source == 'admin_request' and active_role in ('ADMIN', 'CAMPUS_ADMIN') and booking.booked_by_id == request.user.pk:
                return JsonResponse({'error': 'Another Admin or Campus Admin must review this booking.'}, status=403)
            if active_role == 'HOSPITALITY' and booking.booking_source == 'hospitality_request' and action in ('approve', 'confirm', 'reject', 'request_changes'):
                return JsonResponse({'error': 'HOSPITALITY bookings require Admin or Campus Admin review.'}, status=403)
            if active_role == 'HOSPITALITY' and booking.booking_source == 'hospitality_request' and action == 'withdraw' and booking.booked_by_id != request.user.pk:
                return JsonResponse({'error': 'You can only withdraw your own request.'}, status=403)
            now = timezone.now()
            previous = booking.status
            if action == 'edit':
                if active_role != 'HOD' or booking.booked_by_id != request.user.pk:
                    return JsonResponse({'error': 'Only the HOD who submitted this booking can edit it.'}, status=403)
                if booking.booking_source != 'hod_request' or booking.status != 'changes_requested':
                    return JsonResponse({'error': 'Only a HOD booking with requested changes can be resubmitted.'}, status=409)
                purpose = request.POST.get('purpose', '').strip()
                if not purpose:
                    return JsonResponse({'error': 'Booking purpose is required.'}, status=400)
                values = slot(request.POST, booking, reserve_pending=True)
                apply_slot(booking, values)
                booking.purpose = purpose
                booking.details = request.POST.get('details', '').strip()
                booking.title = request.POST.get('subject_name', '').strip()[:150] or purpose[:150]
                booking.subject_code = request.POST.get('subject_code', '').strip()[:50]
                booking.subject_name = request.POST.get('subject_name', '').strip()[:150]
                booking.status = 'pending'
                booking.confirmed_by = None
                booking.confirmed_at = None
                booking.admin_decided_by = None
                booking.admin_decided_at = None
                booking.admin_comment = ''
                booking.withdrawal_reason = ''
                booking.withdrawn_by = None
                booking.withdrawn_at = None
                booking.reviewed_by = None
                booking.reviewed_at = None
                booking.save()
                history = audit(booking, request.user, active_role, 'Resubmitted', previous, purpose)
                revision_token = request.POST.get('revision_token', '').strip()
                if revision_token:
                    from .booking_revisions import discard_draft
                    discard_draft(request, revision_token)
                from .classroom_email import queue_booking_email
                queue_booking_email(booking, 'Resubmitted', history.pk, purpose)
            elif action in ('approve', 'confirm'):
                if previous not in ('pending', 'hod_approved'):
                    return JsonResponse({'error': 'Only pending requests can be approved.'}, status=409)
                apply_slot(booking, slot({}, booking, reserve_pending=False))
                booking.status = 'confirmed'
                booking.confirmed_by, booking.confirmed_at = request.user, now
                event = 'Approved' if action == 'approve' else 'Confirmed'
            elif action == 'reject':
                if previous != 'pending':
                    return JsonResponse({'error': 'Only pending requests can be rejected.'}, status=409)
                booking.status = 'hod_rejected' if active_role == 'HOD' or booking.booking_source == 'hod_request' and active_role == 'HOSPITALITY' else 'admin_rejected'
                event = 'Rejected'
            elif action == 'request_changes':
                if previous != 'pending':
                    return JsonResponse({'error': 'Changes can only be requested for pending bookings.'}, status=409)
                booking.status = 'changes_requested'
                event = 'Changes Requested'
            else:
                if previous not in ('pending', 'hod_approved', 'confirmed'):
                    return JsonResponse({'error': 'This booking can no longer be withdrawn.'}, status=409)
                booking.status = 'withdrawn'
                booking.withdrawal_reason = comment
                booking.withdrawn_by = request.user
                booking.withdrawn_at = now
                event = 'Withdrawn'
            if booking.booking_source == 'hod_request' and (active_role == 'HOD' or active_role == 'HOSPITALITY'):
                booking.reviewed_by, booking.reviewed_at, booking.review_comment = request.user, now, comment
            else:
                booking.admin_decided_by, booking.admin_decided_at, booking.admin_comment = request.user, now, comment
            booking.save()
            history = audit(booking, request.user, active_role, event, previous, comment)
            from .classroom_email import queue_booking_email
            queue_booking_email(booking, event, history.pk, comment)
    except BookingConflict as error:
        return error.response()
    except (ValueError,TypeError) as error:
        return JsonResponse({'error':str(error), **({'code':'slot_unavailable'} if str(error).startswith(('Classroom unavailable!','This campus is closed for ','You already have an overlapping classroom')) else {})},status=400)
    except DatabaseError:
        return JsonResponse({'error':'Booking data is busy or unavailable. Please retry.'},status=503)
    return JsonResponse({'message': booking.management_status_label, 'status': booking.status, 'booking_id': booking.pk})


@login_required
@require_GET
def classroom_requests(request):
    from .class_utilization import _campus_filter_options, _load_room_catalog
    r = role(request.user)
    if r not in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOD', 'HOI'):
        raise PermissionDenied
    revision_token = None
    qs = visible(request.user, r).order_by('-created_at')
    campus_codes = list(qs.order_by().values_list('campus_code', flat=True).distinct())
    if request.GET.get('booking_id'):
        qs=qs.filter(pk=request.GET['booking_id']) if request.GET['booking_id'].isdigit() else qs.none()
    for field, lookup in [('campus','campus_code__iexact'), ('building','building_name__icontains'), ('room','room_code__icontains'), ('department','requester_department__iexact'), ('teacher','teacher_name__icontains')]:
        if request.GET.get(field):
            qs = qs.filter(**{lookup: request.GET[field]})
    if request.GET.get('date'):
        try:
            qs = qs.filter(booking_date=date.fromisoformat(request.GET['date']))
        except ValueError:
            qs = qs.none()
    if request.GET.get('q'):
        query = request.GET['q']
        qs = qs.filter(Q(teacher_id__icontains=query) | Q(room_code__icontains=query))
    from django.db.models import Count
    counts = dict(qs.order_by().values('status').annotate(total=Count('pk')).values_list('status', 'total'))
    groups = [('all', 'All Requests', tuple(value for value, label in Booking.STATUS_CHOICES)),
              ('pending', 'Pending Approval', ('pending',)),
              ('changes_requested', 'Changes Requested', ('changes_requested',)),
              ('approved', 'Approved', ('hod_approved', 'confirmed')),
              ('rejected', 'Rejected', ('hod_rejected', 'admin_rejected')),
              ('withdrawn', 'Withdrawn', ('withdrawn',))]
    summary = []
    total = sum(counts.values())
    for key, label, values in groups:
        count = sum(counts.get(value, 0) for value in values)
        params = request.GET.copy()
        params.pop('status', None)
        params.pop('status_group', None)
        if key != 'all':
            params['status_group'] = key
        summary.append({'key': key, 'label': label, 'count': count,
                        'url': '?' + params.urlencode(),
                        'active': request.GET.get('status_group', 'all') == key and not request.GET.get('status')})
    if request.GET.get('status'):
        qs = qs.filter(status=request.GET['status'])
    selected_group = request.GET.get('status_group')
    if selected_group == 'closed':  # Preserve old bookmarked filter URLs.
        qs = qs.filter(status__in=('withdrawn','cancelled'))
    elif selected_group and selected_group != 'all':
        qs = qs.filter(status__in=next((values for key, label, values in groups if key == selected_group), ()))
    rooms, catalog_rooms, error = [], [], ''
    try:
        catalog_rooms = _load_room_catalog()[0]
        if r in ('TEACHER', 'ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOD'):
            rooms = (catalog_rooms if r == 'HOSPITALITY' else
                     [room for room in catalog_rooms if campus_key(room.get('campus')) == campus_key(request.user.campus)])
    except DatabaseError:
        error = 'Room master is unavailable. Some campus options may be missing.'
    campuses = _campus_filter_options(catalog_rooms, campus_codes, request.user.campus or '')
    assigned_hods = {}
    assignments = UserGroups.objects.filter(group__name='HOD', is_block=False,
                                           is_active=True, user__is_active=True).select_related('user')
    for assignment in assignments:
        hod = assignment.user
        scope = ((hod.campus or '').strip().casefold(), (hod.dept_code or '').strip().casefold())
        if all(scope):
            assigned_hods.setdefault(scope, set()).add(hod.get_full_name() or hod.username)
    for booking in qs:
        scope = (booking.requester_campus.strip().casefold(), booking.requester_department.strip().casefold())
        booking.assigned_hod_names = ', '.join(sorted(assigned_hods.get(scope, ()))) or 'Not Assigned'
    return render(request, 'workspace/classroom_requests.html', {'bookings': qs, 'revision_token':revision_token, 'request_summary': summary, 'request_total': total, 'booking_role': r, 'rooms': rooms, 'room_error': error, 'campuses': campuses, 'statuses': Booking.STATUS_CHOICES, 'filters': request.GET})


@login_required
@require_GET
def booking_updates(request):
    """Scoped DB version for lightweight polling; never includes unrelated request data."""
    from django.db.models import Max, Count
    summary = visible(request.user).aggregate(count=Count('id'), modified=Max('modified_at'), history=Max('history__id'))
    held = visible(request.user).filter(status__in=['pending','hod_approved','confirmed']).aggregate(modified=Max('modified_at'), count=Count('id'))
    from .models import ClassroomMaintenance, ClassroomTransfer
    maintenance = ClassroomMaintenance.objects.filter(campus__iexact=request.user.campus or '').aggregate(modified=Max('updated_at'), count=Count('id'))
    transfers = ClassroomTransfer.objects.all()
    if role(request.user) not in ('ADMIN', 'CAMPUS_ADMIN'):
        campus = (request.user.campus or '__unassigned__').strip() + '|'
        transfers = transfers.filter(Q(original_room_key__istartswith=campus) | Q(destination_room_key__istartswith=campus))
    transfer_version = transfers.aggregate(latest=Max('pk'), withdrawn=Max('withdrawn_at'), count=Count('id'))
    return JsonResponse({'version': str(summary) + str(held) + str(maintenance) + str(transfer_version)})


@login_required
@require_GET
def faculty_edit_data(request):
    r = role(request.user)
    booking_id = request.GET.get('booking_id', '')
    if r != 'HOD' or not booking_id.isdigit():
        return JsonResponse({'error': 'Only the HOD owner can edit this booking.'}, status=403)
    booking = Booking.objects.filter(
        pk=int(booking_id),
        booked_by=request.user,
        booking_source='hod_request',
        status='changes_requested',
        is_active=True,
    ).first()
    if booking is None:
        return JsonResponse({'error': 'This booking is not available for resubmission.'}, status=404)
    return JsonResponse(edit_payload(booking))


def edit_payload(booking):
    from .class_utilization import _load_room_catalog,_resolve_room
    rooms,by_key,aliases=_load_room_catalog()
    room=by_key.get(booking.room_key) or _resolve_room({'campus_code':booking.campus_code,'building_name':booking.building_name,'room_number':booking.room_code},by_key,aliases)
    initial={'room_key':room['key'] if room else '', 'booking_date':str(booking.booking_date),'from_time':booking.from_time.strftime('%H:%M'),'to_time':booking.to_time.strftime('%H:%M'),'duration_hours':booking.duration_hours,'purpose':booking.purpose,'details':booking.details}
    comments = [{'role': entry.user_role, 'comment': entry.display_details['comments'],
                 'reviewer': (entry.performed_by.get_full_name() or entry.performed_by.username) if entry.performed_by else '',
                 'at': entry.created_at.isoformat()}
                for entry in booking.history.all() if entry.action=='Changes Requested']
    original = {**initial, 'campus': room['campus'] if room else booking.campus_code,
                'building': room['building'] if room else booking.building_name,
                'room_name': room['room_name'] if room else booking.room_code,
                'floor': room.get('floor_code', '') if room else ''}
    return {'initial':initial,'original':original,'rooms':rooms,'subject_code':booking.subject_code,
                         'subject_name':booking.subject_name,'review_comments':comments,
                         'status':booking.status,'revision':booking.modified_at.isoformat()}
