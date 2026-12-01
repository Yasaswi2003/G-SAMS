"""Prepare and commit multi-period classroom transfers."""
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import class_utilization as cu
from .booking_workflow import lock_bookings
from .classroom_transfer import availability, local_now, location_label, read_occurrence, transfer_access
from .holidays import closures_on
from .models import ClassroomTransfer, ClassroomTransferRequest


REASONS = (
    'Classroom Maintenance', 'Room Capacity Issue', 'Faculty Requirement', 'Department Requirement',
    'Classroom Infrastructure Issue', 'Academic Schedule Change', 'Administrative Requirement', 'Other',
)


def audit(record, user, action, note=''):
    record.audit = [*record.audit, {
        'action': action, 'by': (user.get_full_name() or user.get_username()) if user else 'System',
        'at': timezone.now().isoformat(), 'note': note,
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
                for occurrence in record.occurrences.order_by('-class_date'):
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
                record.save(update_fields=['status', 'data', 'audit'])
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
    for key in ('empid', 'subject', 'week', 'room', 'type', 'effective', 'end', 'reason', 'other', 'remarks'):
        value = payload.get(key, '')
        if not isinstance(value, str) or len(value) > 1000:
            raise ValueError('Invalid transfer form data.')
        data[key] = value.strip()
    tokens = payload.get('slots', [])
    if not isinstance(tokens, list) or len(tokens) > 100 or any(
        not isinstance(token, str) or len(token) > 2000 for token in tokens
    ):
        raise ValueError('Invalid timetable slots.')
    data['slots'] = list(dict.fromkeys(tokens))
    return data


def plan_transfer(data, user, catalog, *, details=False, require_reason=False):
    if not data['slots']:
        raise ValueError('Select at least one timetable slot.')
    choices = {}
    for token in data['slots']:
        faculty, row, day, start, end = read_occurrence(token, user, catalog, saved=True)
        identity = (cu._normalise(faculty['id']), row['subject_name'], row['subject_code'], cu.get_current_semester(day))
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


def verify_rooms(catalog, faculty, periods, room_key=None):
    _, by_key, aliases = catalog
    blocked_periods = {}
    blocked_states = defaultdict(set)
    held = set(ClassroomTransfer.objects.filter(
        class_date__range=(periods[0][1], periods[-1][1]),
        occurrence_key__in={row['occurrence_key'] for row, _, _, _ in periods},
    ).values_list('class_date', 'occurrence_key'))
    schedules_by_week = {}
    schedules_by_term = {}
    transfers_by_week = defaultdict(list)
    for transfer in ClassroomTransfer.objects.filter(class_date__range=(
        periods[0][1] - timedelta(days=periods[0][1].weekday()),
        periods[-1][1] + timedelta(days=6 - periods[-1][1].weekday()),
    )):
        transfers_by_week[transfer.class_date - timedelta(days=transfer.class_date.weekday())].append(transfer)
    candidates = {}
    for row, day, start, end in periods:
        if (day, row['occurrence_key']) in held:
            raise ValueError(f'The original class on {day:%a %d %b} at {start:%H:%M} has already been transferred.')
        week = day - timedelta(days=day.weekday())
        if week not in schedules_by_week:
            term = cu.get_current_semester(day)
            if term not in schedules_by_term:
                schedules_by_term[term] = cu._load_timetable(term, by_key, aliases)
            schedules_by_week[week] = cu.apply_room_transfers(schedules_by_term[term], transfers_by_week[week], by_key)
        rooms = availability(catalog, faculty, row, day, start, end,
                             schedules=schedules_by_week[week], room_key=room_key)
        for room in rooms:
            entry = candidates.setdefault(room['key'], {
                **room, 'type': by_key[room['key']]['room_type_label'],
                'capacity': by_key[room['key']]['capacity'], 'available_periods': 0,
                'total_periods': len(periods),
            })
            if room['state'] == 'Available':
                entry['available_periods'] += 1
            else:
                blocked_states[room['key']].add(room['state'])
                blocked_periods.setdefault(room['key'], []).append(
                    f'{day:%a %d %b %Y} {start:%H:%M}–{end:%H:%M} ({room["state"]})'
                )
    if room_key and (room_key not in candidates or room_key in blocked_periods):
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
        result.append({**room, 'state': state, 'conflicts': conflicts})
    order = {'Available': 0, 'Partially available': 1, 'Booked': 2}
    return sorted(result, key=lambda room: order.get(room['state'], 3))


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
        if action not in ('draft', 'cancel', 'rooms', 'review', 'confirm'):
            raise ValueError('Choose a valid transfer action.')
        data = draft_data(payload)
        with transaction.atomic():
            if action in ('confirm', 'cancel', 'draft', 'review'):
                lock_bookings()
            if pk:
                record = ClassroomTransferRequest.objects.filter(pk=pk).first()
                if record is None or record.initiated_by_id != request.user.pk:
                    raise ValueError('This transfer cannot be edited by this user.')
                if record.status in ('completed', 'cancelled', 'expired'):
                    raise ValueError('This transfer is already closed.')
                original_data, original_status = record.data, record.status
            if action == 'cancel':
                if record is None:
                    record = ClassroomTransferRequest(
                        initiated_by=request.user, data=data, faculty_id=data['empid'],
                    )
                record.status = 'cancelled'
                audit(record, request.user, 'Cancelled')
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
            reviewing = action in ('review', 'confirm')
            faculty, identity, periods, effective, limit = plan_transfer(
                data, request.user, catalog,
                details=reviewing or payload.get('check_range') is True, require_reason=reviewing,
            )
            if action == 'rooms':
                return JsonResponse({'rooms': verify_rooms(catalog, faculty, periods)})
            if not data['room']:
                raise ValueError('Select an eligible new classroom.')
            destination = verify_rooms(catalog, faculty, periods, data['room'])[0]
            record = record or ClassroomTransferRequest(initiated_by=request.user)
            record.data = data
            record.faculty_id = faculty['id']
            record.faculty_name = faculty['name']
            record.department = faculty['department']
            record.subject = f'{identity[1]} | {identity[2]}'
            record.campus = faculty['campus']
            record.destination_key = destination['key']
            record.transfer_type = data['type']
            record.effective_date = effective
            record.end_date = limit
            record.status = 'pending' if action == 'review' else 'completed'
            if action == 'confirm':
                if record.pk is None or record.confirmed_at is not None:
                    raise ValueError('Review the transfer before confirming.')
                # The original request is read again inside the booking mutex above.
                if any(original_data.get(key) != value for key, value in data.items()) or original_status != 'pending':
                    raise ValueError('Review the updated transfer before confirming.')
                record.confirmed_at = timezone.now()
            record.data = {**data, 'preview': {
                'original': sorted({location_label(catalog[1][row['room_key']]) for row, _, _, _ in periods}),
                'destination': destination['label'],
                'periods': [{'date': day.isoformat(), 'timing': f'{start:%H:%M}–{end:%H:%M}',
                             'original': location_label(catalog[1][row['room_key']]),
                             'section': row['section'], 'batch': row['batch'], 'semester': row['semester'],
                             'room': row['room_key']} for row, day, start, end in periods],
            }}
            if action == 'confirm' and original_data.get('preview') != record.data['preview']:
                raise ValueError('The source timetable or classroom has changed. Review the updated transfer.')
            audit(record, request.user, 'Reviewed' if action == 'review' else 'Confirmed')
            record.save()
            if action == 'confirm':
                reason = data['other'] if data['reason'] == 'Other' else data['reason']
                ClassroomTransfer.objects.bulk_create([
                    ClassroomTransfer(
                        request=record, occurrence_key=row['occurrence_key'], master_timetable_id=row['id'],
                        class_date=day, from_time=start, to_time=end, faculty_id=faculty['id'],
                        faculty_name=faculty['name'] or row['instructor_name'], subject_code=row['subject_code'],
                        subject_name=row['subject_name'], original_room_key=row['room_key'],
                        destination_room_key=destination['key'], original_location=location_label(catalog[1][row['room_key']]),
                        destination_location=destination['label'], purpose=reason,
                        transferred_by=request.user,
                        transferred_by_label=request.user.get_full_name() or request.user.get_username(),
                    ) for row, day, start, end in periods
                ])
        return JsonResponse({
            'id': record.pk, 'status': record.status, 'reference': f'RT-{record.pk:06d}',
            'faculty': faculty, 'subject': record.subject, 'original': record.data['preview']['original'],
            'destination': destination['label'], 'period_count': len(periods), 'through': limit.isoformat(),
            'periods': record.data['preview']['periods'],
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
                pending.save(update_fields=['status', 'audit'])
    except DatabaseError:
        return
