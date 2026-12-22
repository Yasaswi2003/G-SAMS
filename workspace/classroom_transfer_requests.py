"""Prepare and commit multi-period classroom transfers."""
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.core import signing
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import class_utilization as cu
from .booking_workflow import lock_bookings, role
from .classroom_transfer import availability, local_now, location_label, read_occurrence, transfer_access
from .holidays import closures_on
from .models import ClassroomTransfer, ClassroomTransferRequest


REASONS = (
    'Classroom Maintenance', 'Room Capacity Issue', 'Faculty Requirement', 'Department Requirement',
    'Classroom Infrastructure Issue', 'Academic Schedule Change', 'Administrative Requirement', 'Other',
)
EDIT_REVIEW_SALT = 'classroom-transfer-edit-review'


def audit(record, user, action, note='', **history):
    record.audit = [*record.audit, {
        'action': action, 'by': (user.get_full_name() or user.get_username()) if user else 'System',
        'user_id': user.pk if user else None, 'at': timezone.now().isoformat(), 'note': note, **history,
    }]


def reconcile_expired(today):
    expired = ClassroomTransferRequest.objects.filter(
        status='completed', transfer_type='temporary', end_date__lt=today,
    )
    if not expired.exists():
        return
    try:
        catalog = cu._load_room_catalog()
        _, by_key, aliases = catalog
        schedules = {}
        for pk in expired.values_list('pk', flat=True):
            with transaction.atomic():
                lock_bookings()
                record = expired.filter(pk=pk).first()
                if record is None:
                    continue
                alerts = []
                checked = set()
                for occurrence in record.occurrences.active().order_by('-class_date'):
                    if occurrence.occurrence_key in checked:
                        continue
                    checked.add(occurrence.occurrence_key)
                    day = record.end_date + timedelta(days=1)
                    day += timedelta(days=(occurrence.class_date.weekday() - day.weekday()) % 7)
                    term = cu.get_current_semester(occurrence.class_date)
                    room = by_key.get(occurrence.original_room_key)
                    while cu.get_current_semester(day) == term and room and closures_on(day, room['campus']):
                        day += timedelta(days=7)
                    if cu.get_current_semester(day) != term:
                        continue
                    if term not in schedules:
                        schedules[term] = cu._load_timetable(term, by_key, aliases)
                    original = next((row for row in schedules[term]
                                     if row['occurrence_key'] == occurrence.occurrence_key), None)
                    if not original or not room:
                        alerts.append(f'{day:%d %b %Y} {occurrence.original_location}. The source timetable changed.')
                        continue
                    state = availability(catalog, {'campus': room['campus_key']}, original, day,
                                         occurrence.from_time, occurrence.to_time,
                                         room_key=room['key'], restoring=True)
                    if not state or state[0]['state'] != 'Available':
                        reason = state[0]['state'] if state else 'Room unavailable'
                        alerts.append(f'{day:%d %b %Y} {occurrence.from_time:%H:%M} {occurrence.original_location}. {reason}.')
                        ClassroomTransfer.objects.get_or_create(
                            class_date=day, occurrence_key=occurrence.occurrence_key,
                            defaults={
                                'request': record, 'master_timetable_id': original['id'],
                                'from_time': occurrence.from_time, 'to_time': occurrence.to_time,
                                'faculty_id': occurrence.faculty_id, 'faculty_name': occurrence.faculty_name,
                                'subject_code': occurrence.subject_code, 'subject_name': occurrence.subject_name,
                                'original_room_key': occurrence.original_room_key,
                                'original_location': occurrence.original_location,
                                'destination_location': 'Classroom reassignment required',
                                'purpose': 'Temporary transfer ended. ' + reason,
                                'transferred_by_label': 'System',
                            },
                        )
                if alerts:
                    record.data = {**record.data, 'restoration_alerts': alerts}
                record.status = 'expired'
                audit(record, None, 'Expired', 'Restoration requires review.' if alerts else 'Original allocation retained.')
                record.save(update_fields=['status', 'data', 'audit', 'updated_at'])
    except (DatabaseError, ValueError):
        # Keep unprocessed transfers eligible for the next reconciliation run.
        return


def read_date(data, field):
    try:
        return date.fromisoformat(data.get(field, ''))
    except (TypeError, ValueError) as error:
        raise ValueError('Enter valid transfer dates.') from error


def draft_data(payload):
    data = {}
    for key in ('empid', 'subject', 'week', 'room', 'type', 'effective', 'end', 'reason', 'other', 'remarks', 'seats'):
        value = payload.get(key, '')
        if not isinstance(value, str) or len(value) > 1000:
            raise ValueError('Invalid transfer form data.')
        data[key] = value.strip()
    seats = data['seats']
    if type(payload.get('available_only', False)) is not bool:
        raise ValueError('Choose whether to transfer only available periods.')
    data['available_only'] = '1' if payload.get('available_only') else ''
    if seats and (not seats.isascii() or not seats.isdecimal() or len(seats) > 5 or int(seats) < 1):
        raise ValueError('Enter a valid number of required seats.')
    tokens = payload.get('slots', [])
    if not isinstance(tokens, list) or len(tokens) > 100 or any(
        not isinstance(token, str) or len(token) > 2000 for token in tokens
    ):
        raise ValueError('Invalid timetable slots.')
    data['slots'] = list(dict.fromkeys(tokens))
    return data


def plan_transfer(data, user, catalog, *, details=False, require_reason=False, trusted_tokens=()):
    if not data['slots']:
        raise ValueError('Select at least one timetable slot.')
    choices = {}
    for token in data['slots']:
        faculty, row, day, start, end = read_occurrence(
            token, user, catalog, saved=True, trusted=token in trusted_tokens,
        )
        identity = (cu._normalise(faculty['id']), row['subject_name'], row['subject_code'], cu.get_current_semester(day))
        active_role = role(user)
        if active_role == 'HOSPITALITY' and user.dept_code and str(row.get('dept_code') or '').strip().casefold() != user.dept_code.strip().casefold():
            raise ValueError('This class is outside your authorized department.')
        choices.setdefault(identity, {})[row['occurrence_key']] = (row, day, start, end)
    if len(choices) != 1:
        raise ValueError('Select timetable slots for a single faculty member, subject and academic term.')
    identity, slots = next(iter(choices.items()))
    term = identity[3]
    if cu._normalise(data['empid']) != identity[0] or json.loads(data['subject'] or '[]') != [identity[2], identity[1]]:
        raise ValueError('The selected timetable slots do not match the faculty member and subject.')

    if details:
        if data['type'] not in ('temporary', 'permanent'):
            raise ValueError('Select a transfer type.')
        if require_reason and (data['reason'] not in REASONS or (data['reason'] == 'Other' and not data['other'])):
            raise ValueError('Select a reason and specify it when choosing Other.')
        effective = read_date(data, 'effective')
        term_start_year = int(term[:4])
        term_end = date(term_start_year, 12, 31) if term.endswith('ODD') else date(term_start_year + 1, 6, 30)
        limit = read_date(data, 'end') if data['type'] == 'temporary' else term_end
        if effective < local_now().date() or limit < effective or limit > term_end or cu.get_current_semester(effective) != term:
            raise ValueError('Choose a current or future date range within the selected academic term.')
    else:
        effective = min(slot[1] for slot in slots.values())
        limit = max(slot[1] for slot in slots.values())

    periods = []
    for row, selected, start, end in slots.values():
        if details:
            first = effective + timedelta(days=(selected.weekday() - effective.weekday()) % 7)
            dates = (first + timedelta(days=offset) for offset in range(0, (limit - first).days + 1, 7))
        else:
            dates = (selected,)
        valid = [(row, day, start, end) for day in dates if not closures_on(day, row['campus'])]
        if not valid or any(datetime.combine(day, start) <= local_now().replace(tzinfo=None) for _, day, _, _ in valid):
            raise ValueError('Each selected slot needs a future class occurrence within the transfer dates.')
        periods.extend(valid)
    periods.sort(key=lambda period: (period[1], period[2], period[3]))
    for first, second in zip(periods, periods[1:]):
        if first[1] == second[1] and first[3] > second[2]:
            raise ValueError(f'Selected classes overlap on {second[1]:%a %d %b} at {second[2]:%H:%M}.')
    return faculty, identity, periods, effective, limit


def verify_rooms(catalog, faculty, periods, room_key=None, *, released=(), seats=0, available_only=False):
    _, by_key, aliases = catalog
    blocked_periods = {}
    blocked_states = defaultdict(set)
    blocked_indexes = defaultdict(set)
    allocations = ClassroomTransfer.objects.active().exclude(pk__in=released)
    held = set(allocations.filter(
        class_date__range=(periods[0][1], periods[-1][1]),
        occurrence_key__in={key for row, _, _, _ in periods
                            for key in (row['occurrence_key'], cu.exact_transfer_key(row))},
    ).values_list('class_date', 'occurrence_key'))
    schedules_by_week = {}
    schedules_by_term = {}
    transfers_by_week = defaultdict(list)
    for transfer in allocations.during(
        periods[0][1] - timedelta(days=periods[0][1].weekday()),
        periods[-1][1] + timedelta(days=6 - periods[-1][1].weekday()),
    ):
        for week in {day - timedelta(days=day.weekday()) for day in (transfer.class_date, transfer.destination_date) if day}:
            transfers_by_week[week].append(transfer)
    candidates = {}
    for index, (row, day, start, end) in enumerate(periods):
        if (day, row['occurrence_key']) in held or (day, cu.exact_transfer_key(row)) in held:
            raise ValueError(f'The original class on {day:%a %d %b} at {start:%H:%M} has already been transferred.')
        week = day - timedelta(days=day.weekday())
        term = cu.get_current_semester(day)
        schedule_key = (week, term)
        if schedule_key not in schedules_by_week:
            if term not in schedules_by_term:
                schedules_by_term[term] = cu._load_timetable(term, by_key, aliases)
            schedules_by_week[schedule_key] = cu.apply_room_transfers(
                schedules_by_term[term], transfers_by_week[week], by_key, week_start=week,
            )
        rooms = availability(catalog, faculty, row, day, start, end,
                             schedules=schedules_by_week[schedule_key], room_key=room_key, all_campuses=True)
        for room in rooms:
            capacity = by_key[room['key']]['capacity']
            if room['state'] == 'Available' and seats:
                if capacity is None:
                    room['state'] = 'Capacity not recorded'
                elif capacity < seats:
                    room['state'] = 'Insufficient capacity'
            entry = candidates.setdefault(room['key'], {
                **room, 'type': by_key[room['key']]['room_type_label'],
                'capacity': capacity, 'available_periods': 0,
                'total_periods': len(periods),
            })
            if room['state'] == 'Available':
                entry['available_periods'] += 1
            else:
                blocked_indexes[room['key']].add(index)
                blocked_states[room['key']].add(room['state'])
                blocked_periods.setdefault(room['key'], []).append(
                    f'{day:%a %d %b %Y} {start:%H:%M}–{end:%H:%M} ({room["state"]})'
                )
    if room_key and (room_key not in candidates or (
        blocked_periods.get(room_key) and not (
            available_only and candidates[room_key]['available_periods'] and blocked_states[room_key] == {'Occupied'}
        )
    )):
        conflicts = blocked_periods.get(room_key, [])
        raise ValueError('Classroom unavailable. ' + ('; '.join(conflicts) if conflicts else 'Choose another classroom.'))
    result = []
    for key, room in candidates.items():
        conflicts = blocked_periods.get(key, [])
        if not conflicts:
            state = 'Available'
        elif room['available_periods']:
            state = 'Partially available'
        elif 'Occupied' in blocked_states[key]:
            state = 'Booked'
        elif 'Under maintenance' in blocked_states[key]:
            state = 'Under maintenance'
        else:
            state = room['state']
        result.append({
            **room, 'state': state, 'conflicts': conflicts,
            'has_maintenance': 'Under maintenance' in blocked_states[key],
            'can_transfer_available': state == 'Partially available' and blocked_states[key] == {'Occupied'},
            **({'blocked_indexes': sorted(blocked_indexes[key])} if room_key else {}),
        })
    order = {'Available': 0, 'Partially available': 1, 'Booked': 2}
    return sorted(result, key=lambda room: order.get(room['state'], 3))


def future_allocations(record):
    now = local_now()
    return record.occurrences.active().filter(
        Q(class_date__gt=now.date()) | Q(class_date=now.date(), from_time__gt=now.time()),
    )


def verify_restoration(catalog, allocations, released, replacement=()):
    _, rooms, aliases = catalog
    schedules = {}
    for occurrence in allocations:
        day = occurrence.class_date
        if (day, occurrence.occurrence_key) in replacement:
            continue
        room = rooms.get(occurrence.original_room_key)
        monday = day - timedelta(days=day.weekday())
        term = cu.get_current_semester(day)
        schedule_key = (monday, term)
        if schedule_key not in schedules:
            master = cu._load_timetable(term, rooms, aliases)
            overrides = ClassroomTransfer.objects.active().during(monday, monday + timedelta(days=6)).exclude(pk__in=released)
            schedules[schedule_key] = (master, cu.apply_room_transfers(master, overrides, rooms, week_start=monday))
        master, schedule = schedules[schedule_key]
        row = next((row for row in master if row['occurrence_key'] == occurrence.occurrence_key), None)
        options = availability(
            catalog, {'campus': room['campus_key']}, row, day, occurrence.from_time, occurrence.to_time,
            schedules=schedule, room_key=room['key'], restoring=True,
        ) if room and row and row['room_key'] == room['key'] else []
        if not options or options[0]['state'] != 'Available':
            reason = options[0]['state'] if options else 'Original timetable has changed'
            raise ValueError(
                f'Cannot restore {occurrence.original_location} on {day:%d %b %Y} '
                f'at {occurrence.from_time:%H:%M}. {reason}.'
            )


def transfer_preview(catalog, periods, destination):
    return {
        'original': sorted({location_label(catalog[1][row['room_key']]) for row, _, _, _ in periods}),
        'destination': destination['label'],
        'periods': [{'date': day.isoformat(), 'timing': f'{start:%H:%M}–{end:%H:%M}',
                     'original': location_label(catalog[1][row['room_key']]),
                     'section': row['section'], 'batch': row['batch'], 'semester': row['semester'],
                     'room': row['room_key']} for row, day, start, end in periods],
    }


@transfer_access
@require_POST
def request_action(request):
    record = None
    action = None
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError('Invalid transfer data.')
        action = payload.get('action')
        pk = payload.get('id')
        if pk is not None and (type(pk) is not int or pk < 1):
            raise ValueError('Invalid transfer reference.')
        if action not in ('draft', 'cancel', 'rooms', 'review', 'confirm', 'review_edit', 'edit'):
            raise ValueError('Choose a valid transfer action.')
        data = draft_data(payload)
        modification = payload.get('modification_reason', '')
        if not isinstance(modification, str) or len(modification) > 1000:
            raise ValueError('Enter a modification reason of up to 1,000 characters.')
        modification = modification.strip()
        with transaction.atomic():
            if action != 'rooms':
                lock_bookings()
            managed = False
            allocations = []
            if pk:
                record = ClassroomTransferRequest.objects.filter(pk=pk).first()
                if record and record.transfer_type == 'immediate':
                    raise ValueError('This transfer was applied by the immediate transfer workflow.')
                managed = bool(record and record.status == 'completed' and record.confirmed_at)
                if record is None or (not managed and record.initiated_by_id != request.user.pk):
                    raise ValueError('This transfer cannot be edited by this user.')
                if record.status in ('cancelled', 'expired') or (record.status == 'completed' and not managed):
                    raise ValueError('This transfer is already closed.')
                if managed:
                    if action not in ('rooms', 'cancel', 'review_edit', 'edit'):
                        raise ValueError('Use Manage Transfers to change a confirmed transfer.')
                    allocations = list(future_allocations(record))
                    if not allocations:
                        raise ValueError('This transfer has no future timetable periods to change.')
                original_data, original_status = record.data, record.status
            if action in ('review_edit', 'edit') and not managed:
                raise ValueError('Select a confirmed transfer to modify.')
            released = [occurrence.pk for occurrence in allocations]
            if action == 'cancel':
                if record is None:
                    record = ClassroomTransferRequest(
                        initiated_by=request.user, data=data, faculty_id=data['empid'],
                    )
                if managed:
                    if not modification:
                        raise ValueError('Enter a cancellation reason.')
                    verify_restoration(cu._load_room_catalog(), allocations, released)
                    record.occurrences.filter(pk__in=released).delete()
                record.status = 'cancelled'
                audit(record, request.user, 'Cancelled', modification,
                      **({'before': original_data.get('preview', {})} if managed else {}))
                record.save()
                return JsonResponse({'id': record.pk, 'status': record.status})

            if action == 'draft':
                record = record or ClassroomTransferRequest(initiated_by=request.user)
                record.data = data
                record.faculty_id = data['empid']
                record.subject = data['subject']
                record.destination_key = data['room']
                record.transfer_type = data['type']
                record.status = 'draft'
                audit(record, request.user, 'Draft saved')
                record.save()
                return JsonResponse({'id': record.pk, 'status': record.status})

            catalog = cu._load_room_catalog()
            reviewing = action in ('review', 'confirm', 'review_edit', 'edit')
            faculty, identity, periods, effective, limit = plan_transfer(
                data, request.user, catalog,
                details=reviewing or payload.get('check_range') is True, require_reason=reviewing,
                trusted_tokens=set(original_data.get('slots', ())) if managed else (),
            )
            availability_options = {'released': released, 'seats': int(data['seats'] or 0)}
            if action == 'rooms':
                return JsonResponse({'rooms': verify_rooms(catalog, faculty, periods, **availability_options)})
            if not data['room']:
                raise ValueError('Select an eligible new classroom.')
            destination = verify_rooms(
                catalog, faculty, periods, data['room'], available_only=bool(data['available_only']),
                **availability_options,
            )[0]
            skipped = destination['conflicts']
            blocked = set(destination['blocked_indexes'])
            periods = [period for index, period in enumerate(periods) if index not in blocked]
            preview = transfer_preview(catalog, periods, destination)
            if skipped:
                preview['skipped'] = skipped
            response = {
                'faculty': faculty, 'subject': f'{identity[1]} | {identity[2]}', 'original': preview['original'],
                'destination': destination['label'], 'period_count': len(periods), 'through': limit.isoformat(),
                'periods': preview['periods'], 'skipped': skipped,
            }
            if managed:
                if not modification:
                    raise ValueError('Enter a reason for modifying the transfer.')
                replacement = {(day, row['occurrence_key']) for row, day, _, _ in periods}
                verify_restoration(catalog, allocations, released, replacement)
                review = {
                    'id': record.pk, 'user': request.user.pk, 'version': record.updated_at.isoformat(),
                    'data': data, 'preview': preview, 'reason': modification,
                }
                if action == 'review_edit':
                    return JsonResponse({**response, 'id': record.pk,
                                         'edit_review': signing.dumps(review, salt=EDIT_REVIEW_SALT)})
                signature = payload.get('edit_review')
                if not isinstance(signature, str) or not signature:
                    raise ValueError('Review the modification before confirming.')
                try:
                    approved = signing.loads(signature, salt=EDIT_REVIEW_SALT, max_age=3600)
                except signing.BadSignature as error:
                    raise ValueError('Review the modification before confirming.') from error
                if approved != review:
                    raise ValueError('The transfer or its availability changed. Review it again.')
                record.occurrences.filter(pk__in=released).delete()
            record = record or ClassroomTransferRequest(initiated_by=request.user)
            record.data = data
            record.faculty_id = faculty['id']
            record.faculty_name = faculty['name']
            record.department = faculty['department']
            record.subject = f'{identity[1]} | {identity[2]}'
            record.campus = destination['campus']
            record.destination_key = destination['key']
            record.transfer_type = data['type']
            record.effective_date = effective
            record.end_date = limit
            record.status = 'pending' if action == 'review' else 'completed'
            if action == 'confirm':
                if record.pk is None or record.confirmed_at is not None:
                    raise ValueError('Review the transfer before confirming.')
                # The original request is read again inside the booking mutex above.
                if any(original_data.get(key, '') != value for key, value in data.items()) or original_status != 'pending':
                    raise ValueError('Review the updated transfer before confirming.')
                record.confirmed_at = timezone.now()
            record.data = {**data, 'preview': preview}
            if action == 'confirm' and original_data.get('preview') != record.data['preview']:
                raise ValueError('The source timetable or classroom has changed. Review the updated transfer.')
            if action == 'edit':
                audit(record, request.user, 'Modified', modification,
                      before=original_data.get('preview', {}), after=preview)
            else:
                audit(record, request.user, 'Reviewed' if action == 'review' else 'Confirmed')
            record.save()
            if action in ('confirm', 'edit'):
                reason = data['other'] if data['reason'] == 'Other' else data['reason']
                actor_role = role(request.user)
                ClassroomTransfer.objects.bulk_create([
                    ClassroomTransfer(
                        request=record, occurrence_key=row['occurrence_key'], master_timetable_id=row['id'],
                        class_date=day, from_time=start, to_time=end, faculty_id=faculty['id'],
                        faculty_name=faculty['name'] or row['instructor_name'], subject_code=row['subject_code'],
                        subject_name=row['subject_name'], original_room_key=row['room_key'],
                        destination_room_key=destination['key'], original_location=location_label(catalog[1][row['room_key']]),
                        destination_location=destination['label'], purpose=reason,
                        transferred_by=request.user, transferred_by_role=actor_role,
                        transferred_by_label=request.user.get_full_name() or request.user.get_username(),
                    ) for row, day, start, end in periods
                ])
                if action == 'confirm':
                    from .classroom_email import transfer_email
                    from .room_transfer_history import session

                    transfer_email(f'group:{record.pk}', request.user, reason,
                                   [session(item) for item in record.occurrences.all()])
        return JsonResponse({
            'id': record.pk, 'status': record.status, 'reference': f'RT-{record.pk:06d}',
            **response,
        })
    except (ValueError, OverflowError) as error:
        record_failure(action, record, request.user, str(error))
        return JsonResponse({'error': str(error)}, status=400)
    except DatabaseError:
        record_failure(action, record, request.user, 'The transaction was rolled back.')
        return JsonResponse({'error': 'The transfer could not be saved. Refresh and try again.'}, status=409)


def record_failure(action, record, user, message):
    if action != 'confirm' or record is None:
        return
    try:
        with transaction.atomic():
            lock_bookings()
            pending = ClassroomTransferRequest.objects.filter(pk=record.pk, status='pending', initiated_by=user).first()
            if pending:
                pending.status = 'failed'
                audit(pending, user, 'Confirmation failed', message)
                pending.save(update_fields=['status', 'audit', 'updated_at'])
    except DatabaseError:
        return
