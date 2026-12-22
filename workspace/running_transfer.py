"""Transfer scheduled timetable occurrences and confirmed classroom bookings."""
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.db import DatabaseError, transaction
from django.db.models import Q
from django.db.models.functions import Trim, Upper
from django.http import JsonResponse, QueryDict
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from . import class_utilization as cu
from .booking_workflow import CLASSROOM_OPERATOR_ROLES, audit, lock_bookings, role
from .classroom_transfer import (
    availability, availability_bookings, campus_classrooms, faculty_details, local_now, location_label, transfer_access,
)
from .classroom_maintenance import (
    TRANSFER_REASONS, MaintenanceDetailsError, affected_bookings, save_linked_maintenance, transfer_schedule,
    validate_conflicts, window_map,
)
from .holidays import closures_on
from .models import ClassroomBooking, ClassroomTransfer, ClassroomTransferRequest


REASONS = (
    'Room too small', 'Projector / AC not working', 'Room maintenance', 'Exam scheduling',
    'Special event', 'Faculty request', 'Lab equipment needed', 'Accessibility needs', 'Other',
)
SCOPES = {'class': 'This class only', 'hours': 'Multiple hours', 'day': 'Full day', 'range': 'Custom date range'}
PAST_TRANSFER_DATE = 'Past dates cannot be selected for a classroom transfer. Please choose today or a future date.'
SELECTION_FLOWS = {
    'single': 'Single Period', 'periods': 'Multiple Periods', 'day': 'Entire Day',
    'days': 'Multiple Days', 'week': 'Entire Week', 'range': 'More Than a Week',
}
CLASS_FIELDS = ('instructor_id', 'subject_code', 'subject_name', 'course_code', 'section', 'semester',
                'batch', 'branch_code', 'degree_code', 'dept_code', 'college_code')


@transfer_access
@require_GET
def open_running_transfer(request):
    return redirect(reverse('class_utilization') + '?transfer=running')


def campus_code(value):
    campus = cu._normalise(value)
    return {
        'VIZAG': 'VSP', 'VISAKHAPATNAM': 'VSP',
        'HYDERABAD': 'HYD',
        'BENGALURU': 'BLR', 'BANGALORE': 'BLR',
    }.get(campus, campus)


def running_classes(catalog, now, campus=None):
    _, rooms, aliases = catalog
    day = now.date()
    schedule = cu._load_timetable(cu.get_current_semester(day), rooms, aliases, week_start=day)
    weekday = cu.DAYS[day.weekday()]
    running = [
        row for row in schedule if row['weekday'] == weekday and row['room_key'] in rooms
        and (campus is None or campus_code(rooms[row['room_key']]['campus_key']) == campus)
        and not row.get('transferred') and time.fromisoformat(row['exact_start']) <= now.time()
        < time.fromisoformat(row['exact_end']) and not closures_on(day, row['campus'])
    ]
    return schedule, running


def source_details(row, room, day, *, key=None):
    return {
        'key': key or cu.exact_transfer_key(row), 'room': room['key'], 'code': room['room_code'],
        'location': location_label(room), 'subject': row['subject_name'], 'subject_code': row['subject_code'],
        'faculty': row['instructor_name'], 'timetable_id': row['id'], 'student_count': row.get('student_count'),
        'capacity': room['capacity'], 'class_label': ' · '.join(filter(None, (
            row['course_code'] or row['branch_code'], row['batch'],
            'Section ' + row['section'] if row['section'] else '',
        ))),
        'time': f'{day:%A, %d %b %Y} · {row["exact_start"]}–{row["exact_end"]}',
        'start': row['exact_start'], 'end': row['exact_end'], 'date': day.isoformat(),
    }


def class_status(row, now, running):
    if running:
        return 'Currently running'
    if row.get('transferred'):
        return 'Already transferred'
    if now.time() < time.fromisoformat(row['exact_start']):
        return 'Starts at ' + time.fromisoformat(row['exact_start']).strftime('%H:%M')
    if now.time() >= time.fromisoformat(row['exact_end']):
        return 'Ended at ' + time.fromisoformat(row['exact_end']).strftime('%H:%M')
    return 'Unavailable during campus closure'


def faculty_selection(query, day, campus):
    timetable = cu.active_timetable_rows(cu.get_current_semester(day)).annotate(
        employee_key=Upper(Trim('empid')),
    ).alias(campus_key=Upper(Trim('campus_code'))).exclude(employee_key='').exclude(employee_key__isnull=True)
    if campus:
        timetable = timetable.filter(campus_key=campus)
    if 'employee_search' in query:
        term = query['employee_search'].strip()
        if not 2 <= len(term) <= 100:
            return {'employees': []}
        ids = timetable.filter(Q(employee_key__istartswith=term) | Q(empname__icontains=term)).order_by(
            'employee_key',
        ).values_list('employee_key', flat=True).distinct()[:12]
        employees = []
        for employee in ids:
            try:
                faculty = faculty_details(employee)
            except ValueError:
                continue
            employees.append({key: faculty[key] for key in ('id', 'name', 'department')})
        return {'employees': employees}
    employee = cu._normalise(query.get('employee'))
    subjects = {}
    for code, name in timetable.filter(employee_key=employee).values_list('subject_code', 'subject_name').distinct():
        code = (code or '').strip()
        name = (name or '').strip() or 'Untitled subject'
        if code and code != 'N/A':
            key = json.dumps([code, name])
            subjects[key] = {'id': key, 'code': code, 'name': name}
    if not subjects:
        raise ValueError('This faculty member has no subjects in the current timetable for this campus.')
    return {'faculty': faculty_details(employee), 'subjects': sorted(subjects.values(), key=lambda item: item['name'].casefold())}


def destination_filters(catalog, campus):
    buildings = {}
    for room in campus_classrooms(catalog[0], campus):
        key = room['building_key']
        building = buildings.setdefault(key, {
            'key': key, 'label': cu._building_label(room['building_code'], room['building']), 'floors': set(),
        })
        building['floors'].add(room['floor_code'] or 'Unrecorded')
    result = sorted(buildings.values(), key=lambda item: (item['label'].casefold(), item['key']))
    return [{**building, 'floors': sorted(building['floors'])} for building in result]


def parse_period(value, parser):
    try:
        return parser(value)
    except (ValueError, TypeError) as error:
        raise ValueError('Enter valid dates and times for the transfer duration.') from error


def transfer_plan(params, catalog, source, schedule, now):
    scope = params.get('scope', 'class')
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError('Choose a transfer duration.')
    today = now.date()
    if scope == 'class':
        sessions = [(today, source, time.fromisoformat(source['exact_start']), time.fromisoformat(source['exact_end']))]
        return scope, today, today, sessions, {today: schedule}, None
    start = parse_period(params.get('start_date'), date.fromisoformat)
    end = parse_period(params.get('end_date'), date.fromisoformat) if scope == 'range' else start
    monday = today - timedelta(days=today.weekday())
    this_week = scope == 'range' and start == monday and (end - start).days == 6
    if (start < today and not this_week) or end < start or (end - start).days > 92 or (end - today).days > 366:
        raise ValueError('Choose this week or a range starting today or later, up to 93 days and within the next year.')
    window = None
    if scope == 'hours':
        first = parse_period(params.get('start_time'), time.fromisoformat)
        last = parse_period(params.get('end_time'), time.fromisoformat)
        if first.tzinfo or last.tzinfo or first >= last or (start == today and last <= now.time()):
            raise ValueError('Choose an end time later than the start time and current time.')
        window = (first, last)

    sessions, schedules, cache = [], {}, {}
    campus = catalog[1][source['room_key']]['campus_key']
    cohort = tuple(cu._normalise(source[field]) for field in CLASS_FIELDS)
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        week = day - timedelta(days=day.weekday())
        term = cu.get_current_semester(day)
        if (week, term) not in cache:
            cache[week, term] = cu._load_timetable(term, catalog[1], catalog[2], week_start=day)
        schedules[day] = cache[week, term]
        if day < today or closures_on(day, campus):
            continue
        for row in schedules[day]:
            if (row.get('room_transfer_hold') or row['weekday'] != cu.DAYS[day.weekday()]
                    or campus_code(row['campus_key']) != campus_code(campus)
                    or tuple(cu._normalise(row[field]) for field in CLASS_FIELDS) != cohort):
                continue
            begin, finish = time.fromisoformat(row['exact_start']), time.fromisoformat(row['exact_end'])
            if (day == today and finish <= now.time()) or (window and (begin >= window[1] or finish <= window[0])):
                continue
            if window and (begin < window[0] or finish > window[1]):
                raise ValueError(f'Include the complete class on {day:%d %b}, {begin:%H:%M}–{finish:%H:%M}.')
            if row.get('transferred') or row['room_key'] not in catalog[1]:
                raise ValueError(f'The class on {day:%d %b}, {begin:%H:%M}–{finish:%H:%M}, has already moved or has no recorded room.')
            sessions.append((day, row, begin, finish))
    if not sessions:
        raise ValueError('No matching upcoming class sessions fall within the requested duration.')
    sessions.sort(key=lambda item: (item[0], item[2], item[3]))
    for first, second in zip(sessions, sessions[1:]):
        if first[0] == second[0] and first[3] > second[2]:
            raise ValueError(f'The selected class has overlapping sessions on {second[0]:%d %b} at {second[2]:%H:%M}.')
    return scope, start, end, sessions, schedules, window


def scope_label(scope, start, end):
    return 'Entire week' if scope == 'range' and (end - start).days == 6 else SCOPES[scope]


def plan_details(plan, rooms):
    scope, start, end, sessions, _, window = plan
    return {
        'label': scope_label(scope, start, end), 'start': start.isoformat(), 'end': end.isoformat(),
        'window': [value.strftime('%H:%M') for value in window] if window else [],
        'sessions': [source_details(row, rooms[row['room_key']], day) for day, row, _, _ in sessions],
    }


def plan_destinations(catalog, source, plan, room_key=None, *, partial_conflicts=None, period_rooms=None):
    _, first, _, sessions, schedules, window = plan
    source_rooms = {row['room_key'] for _, row, _, _ in sessions}
    if window:
        windows = [(first, source, *window)]
    else:
        windows = {
            (day, row['room_key'], start, end): (day, row, start, end)
            for day, row, start, end in sessions
        }.values()
    possible = None
    conflicts = []
    available_somewhere, blocked = set(), {}
    faculty = {'campus': catalog[1][source['room_key']]['campus_key']}
    for day, row, start, end in windows:
        eligible = {}
        slot_eligible = {}
        candidates = availability(catalog, faculty, row, day, start, end, schedules=schedules[day],
                                  room_key=room_key, explain=room_key is not None or partial_conflicts is not None)
        for room in candidates:
            meta = catalog[1][room['key']]
            state = 'Original classroom' if room['key'] in source_rooms else room['state']
            if room['state'] == 'Available' and (meta['capacity'] or 0) > 0:
                option = {**room, 'capacity': meta['capacity'], 'type': meta['room_type_label']}
                if period_rooms is not None:
                    slot_eligible[room['key']] = option
                if state == 'Available':
                    eligible[room['key']] = option
                    continue
            if room_key or (partial_conflicts is not None and state != 'Original classroom'):
                conflict = (f'{day:%a, %d %b}, {start:%H:%M}–{end:%H:%M}: '
                            + (room.get('conflict') or (state if state != 'Available' else 'Capacity not recorded')))
                if room_key:
                    conflicts.append(conflict)
                else:
                    entry = blocked.setdefault(room['key'], {'room': room['label'], 'periods': []})
                    entry['periods'].append(conflict)
        if period_rooms is not None:
            period_rooms[(day, row['room_key'], start, end)] = slot_eligible
        if partial_conflicts is not None:
            available_somewhere.update(eligible)
        possible = eligible if possible is None else {key: room for key, room in possible.items() if key in eligible}
        if not possible and not room_key and partial_conflicts is None and period_rooms is None:
            break
    if partial_conflicts is not None:
        partial_conflicts.extend(entry for key, entry in blocked.items() if key in available_somewhere or not window)
    if room_key and not possible:
        room = catalog[1].get(room_key)
        title = f"Room {room['room_code']}" if room else 'This destination'
        raise ValueError(f'{title} is unavailable for the selected period.\n'
                         + ('\n'.join(conflicts) if conflicts else 'Choose another room or adjust the dates.'))
    return list((possible or {}).values())


def destination_schedule(catalog, schedule, periods, day, room_key):
    weekday = cu.DAYS[day.weekday()]
    opening = min((time(cu.TIME_START_DEFAULT), *(start for start, _ in periods)))
    closing = max((time(cu.TIME_END_DEFAULT), *(end for _, end in periods)))
    events = [(start, end, {'status': 'Selected Transfer'}) for start, end in periods]
    for row in schedule:
        if row['weekday'] != weekday:
            continue
        alias = (row['campus_key'], cu._normalise(row['room_code']))
        if row['room_key'] != room_key and (row['room_key'] or room_key not in catalog[2].get(alias, ())):
            continue
        details = source_details(row, catalog[1][room_key], day)
        events.append((time.fromisoformat(row['exact_start']), time.fromisoformat(row['exact_end']), {
            'status': 'Booked' if row.get('room_transfer_hold') else 'Scheduled',
            'subject': 'Room transfer reservation' if row.get('room_transfer_hold') else f'{details["subject_code"]} – {details["subject"]}',
            'faculty': details['faculty'], 'class_label': details['class_label'],
            'student_count': details['student_count'],
        }))
    bookings = ClassroomBooking.objects.filter(
        is_active=True, status__in=('pending', 'hod_approved', 'confirmed'),
        booking_date=day, from_time__lt=closing, to_time__gt=opening,
    ).exclude(status='pending', booking_source='hod_request')
    for booking in bookings:
        room = catalog[1].get(booking.room_key) or cu._resolve_room({
            'campus_code': booking.campus_code, 'building_name': booking.building_name, 'room_number': booking.room_code,
        }, catalog[1], catalog[2])
        alias = (cu._normalise(booking.campus_code), cu._normalise(booking.room_code))
        if (room and room['key'] == room_key) or (not room and room_key in catalog[2].get(alias, ())):
            events.append((booking.from_time, booking.to_time, {'status': 'Booked',
                           'subject': booking.subject_name or booking.title, 'faculty': booking.teacher_name}))
    for window in window_map(day, day, [room_key]).get((room_key, day), ()):
        events.append((window.start, window.end, {'status': 'Maintenance'}))
    boundaries = {opening, closing}
    for start, end, _ in events:
        if start < closing and end > opening:
            boundaries.update((max(start, opening), min(end, closing)))
    ordered = sorted(boundaries)
    return {
        'date': day.strftime('%A, %d %b %Y'),
        'slots': [{
            'start': start.strftime('%H:%M'), 'end': end.strftime('%H:%M'),
            'entries': [entry for begins, ends, entry in events if begins < end and ends > start]
            or [{'status': 'Available'}],
        } for start, end in zip(ordered, ordered[1:])],
    }


def selection_dates(params, today):
    flow = params.get('flow')
    if not isinstance(flow, str) or flow not in SELECTION_FLOWS:
        raise ValueError('Choose a transfer type.')
    if flow == 'week':
        offset = params.get('week', '0')
        if offset not in ('0', '1'):
            raise ValueError('Choose Current Week or Next Week.')
        first = today - timedelta(days=today.weekday()) + timedelta(weeks=int(offset))
        return [first + timedelta(days=day) for day in range(7)]
    if flow == 'days':
        values = params.get('dates')
        if not isinstance(values, list) or not values or len(values) > 93:
            raise ValueError('Choose the dates to display.')
        dates = sorted({parse_period(value, date.fromisoformat) for value in values})
        if dates[0] < today or (dates[-1] - dates[0]).days > 92 or (dates[-1] - today).days > 366:
            raise ValueError('Choose dates starting today or later within 93 days of each other and the next year.')
        return dates
    first = parse_period(params.get('start_date'), date.fromisoformat)
    last = parse_period(params.get('end_date'), date.fromisoformat) if flow == 'range' else first
    span = (last - first).days
    if first < today or span < 0 or span > 92 or (last - today).days > 366 or (flow == 'range' and span < 7):
        raise ValueError('Choose upcoming dates. More Than a Week covers 8 to 93 days.')
    return [first + timedelta(days=day) for day in range(span + 1)]


def source_periods(catalog, room, dates, now):
    return source_periods_for_rooms(catalog, {room['key']: room}, dates, now)


def source_periods_for_rooms(catalog, rooms, dates, now, *, include_approved=False):
    from .room_transfer_history import active_booked_transfers

    rooms = {key: room for key, room in rooms.items() if not room['maintenance']}
    if not rooms:
        return {}
    windows = window_map(dates[0], dates[-1], rooms)
    transferred_bookings = active_booked_transfers(dates[0], dates[-1])
    bookings_by_day = {}
    for booking in ClassroomBooking.objects.filter(
        is_active=True, status__in=('confirmed', 'hod_approved') if include_approved else ('confirmed',),
        booking_date__in=dates,
    ).select_related('booked_by'):
        if booking.pk in transferred_bookings:
            continue
        resolved = catalog[1].get(booking.room_key) or cu._resolve_room({
            'campus_code': booking.campus_code, 'building_name': booking.building_name,
            'room_number': booking.room_code,
        }, catalog[1], catalog[2])
        if resolved and resolved['key'] in rooms:
            bookings_by_day.setdefault(booking.booking_date, []).append((booking, resolved['key']))
    periods, cache = {}, {}
    for day in dates:
        if day < now.date():
            continue
        closed = {campus for campus in {room['campus'] for room in rooms.values()} if closures_on(day, campus)}
        term = cu.get_current_semester(day)
        cache_key = (term, day - timedelta(days=day.weekday()))
        if cache_key not in cache:
            cache[cache_key] = cu._load_timetable(term, catalog[1], catalog[2], room_keys=rooms.keys(), week_start=day)
        candidates = [
            (cu.exact_transfer_key(row), row, None)
            for row in cache[cache_key] if row['weekday'] == cu.DAYS[day.weekday()]
            and row['room_key'] in rooms and not row.get('transferred') and not row.get('room_transfer_hold')
        ]
        for booking, key in bookings_by_day.get(day, []):
            candidates.append((f'booking-{booking.pk}', {
                'id': booking.pk, 'room_key': key, 'subject_code': booking.subject_code,
                'subject_name': booking.subject_name or booking.title,
                'instructor_name': booking.teacher_name or booking.booked_by.get_full_name(),
                'instructor_id': booking.teacher_id or booking.booked_by.emp_id or booking.booked_by.get_username(),
                'course_code': '', 'branch_code': '', 'batch': '', 'section': '',
                'exact_start': booking.from_time.isoformat(), 'exact_end': booking.to_time.isoformat(),
            }, booking))
        for identity, row, booking in candidates:
            key = row['room_key']
            if rooms[key]['campus'] in closed:
                continue
            start, end = time.fromisoformat(row['exact_start']), time.fromisoformat(row['exact_end'])
            if (day == now.date() and end <= now.time()) or any(
                window.start < end and window.end > start for window in windows.get((key, day), ())
            ):
                continue
            period_id = f'{day}:{identity}'
            periods[period_id] = (day, row, start, end, booking)
    return periods


def display_source_period(period_id, period, rooms):
    day, row, _, _, _ = period
    return {**source_details(row, rooms[row['room_key']], day, key=period_id),
            'employee_id': row['instructor_id']}


def faculty_periods(params, catalog, room, campus, now):
    query = params.get('faculty')
    if not isinstance(query, str) or not query.strip():
        raise ValueError('Enter a faculty name or employee ID.')
    if not room or (campus and campus_code(room['campus_key']) != campus):
        raise ValueError('Choose a source classroom on your campus.')
    week_start = parse_period(params.get('week_start'), date.fromisoformat)
    if not -6 <= (week_start - now.date()).days <= 366:
        raise ValueError('Choose an upcoming timetable week.')
    days = [week_start + timedelta(days=offset) for offset in range(7)
            if offset < 5 or params.get('weekends') is True]
    rooms = {key: item for key, item in catalog[1].items()
             if item['campus_key'] == room['campus_key']}
    query = cu._normalise(query)
    results = [display_source_period(key, period, rooms)
               for key, period in source_periods_for_rooms(catalog, rooms, days, now).items()
               if any(query in cu._normalise(period[1].get(field))
                      for field in ('instructor_id', 'instructor_name'))]
    results.sort(key=lambda item: (item['date'], item['start'], item['location']))
    return JsonResponse({'periods': results, 'campus': room['campus_key']})



def range_periods(params, catalog, room, campus, now):
    if not room or (campus and campus_code(room['campus_key']) != campus):
        raise ValueError('Choose a source classroom on your campus.')
    try:
        start = date.fromisoformat(params.get('start_date'))
        end = date.fromisoformat(params.get('end_date'))
    except (ValueError, TypeError) as error:
        raise ValueError('Please select a valid date range.') from error
    span = (end - start).days
    if min(start, end) < now.date():
        raise ValueError(PAST_TRANSFER_DATE)
    if end < start:
        raise ValueError('The end date cannot be earlier than the start date.')
    if span > 92 or (end - now.date()).days > 366:
        raise ValueError('Please select a valid date range of up to 93 days within the next year.')
    dates = [start + timedelta(days=index) for index in range(span + 1)]
    requested_dates = dates
    reference = params.get('reference')
    dates = [day for day in dates if day.weekday() < 5 or params.get('weekends') is True]
    choices = cu._load_semester_choices()
    missing = next((day for day in dates if cu.get_current_semester(day) not in choices), None)
    if missing:
        raise ValueError(f'Timetable data is unavailable for {missing:%d %b %Y}. Choose a supported date range.')
    periods = source_periods(catalog, room, dates, now) if dates else {}
    if reference:
        if not isinstance(reference, str):
            raise ValueError('Select a booked reference class.')
        reference_day = parse_period(reference.partition(':')[0], date.fromisoformat)
        if not 0 <= (reference_day - now.date()).days <= 366:
            raise ValueError('Select an upcoming reference class.')
        match = source_periods(catalog, room, [reference_day], now).get(reference)
        if not match:
            raise ValueError('The reference class is no longer selectable.')
        def identity(period):
            _, row, begin, finish, booking = period
            return (booking.pk if booking else None, *(
                cu._normalise(row.get(field)) for field in (
                    'instructor_id', 'instructor_name', 'subject_code', 'subject_name',
                    'course_code', 'branch_code', 'batch', 'section',
                )
            ), begin, finish)
        periods = {key: period for key, period in periods.items() if identity(period) == identity(match)}
    ordered = sorted(periods, key=lambda key: (periods[key][0], periods[key][2], periods[key][1]['room_key']))
    seen = set()
    items = []
    for key in ordered:
        day, row, begin, finish, _ = periods[key]
        if params.get('after_hours') is not True and (
            begin >= time(cu.TIME_END_DEFAULT) or finish <= time(cu.TIME_START_DEFAULT)
        ):
            continue
        logical_key = (day, row.get('occurrence_key', key))
        if logical_key not in seen:
            items.append(display_source_period(key, periods[key], catalog[1]))
            seen.add(logical_key)
    matched_dates = {item['date'] for item in items}
    return JsonResponse({'periods': items, 'campus': room['campus_key'], 'room_code': room['room_code'],
                         'missing_dates': [day.isoformat() for day in requested_dates
                                           if day.isoformat() not in matched_dates] if reference else []})


def maintenance_periods(params, catalog, room, campus, now):
    if not room or (campus and campus_code(room['campus_key']) != campus):
        raise ValueError('Choose a classroom on your campus.')
    try:
        start = date.fromisoformat(params.get('start_date'))
        end = date.fromisoformat(params.get('end_date'))
    except (ValueError, TypeError) as error:
        raise ValueError('Please select a valid date range.') from error
    if start < now.date() or end < start:
        raise ValueError('Choose a date range starting today or later.')
    if (end - start).days > 92 or (end - now.date()).days > 366:
        raise ValueError('Choose a valid date range of up to 93 days within the next year.')

    dates = [start + timedelta(days=index) for index in range((end - start).days + 1)]
    if params.get('weekends') is not True:
        dates = [day for day in dates if day.weekday() < 5]
    choices = cu._load_semester_choices()
    missing = next((day for day in dates if cu.get_current_semester(day) not in choices), None)
    if missing:
        raise ValueError(f'Timetable data is unavailable for {missing:%d %b %Y}. Choose a supported date range.')

    room_key = room['key']
    if room.get('maintenance'):
        return JsonResponse({'periods': [], 'campus': room['campus_key'], 'room_code': room['room_code']})

    schedules_by_day = defaultdict(list)
    schedule_cache = {}
    for day in dates:
        term = cu.get_current_semester(day)
        monday = day - timedelta(days=day.weekday())
        cache_key = (term, monday)
        if cache_key not in schedule_cache:
            schedule_cache[cache_key] = cu._load_timetable(
                term, catalog[1], catalog[2], room_keys={room_key}, week_start=day,
            )
        schedules_by_day[day] = [
            (row['start_minutes'], row['end_minutes'])
            for row in schedule_cache[cache_key]
            if row.get('room_key') == room_key and row.get('weekday') == cu.DAYS[day.weekday()]
        ]

    bookings_by_day = defaultdict(list)
    bookings = ClassroomBooking.objects.filter(
        is_active=True, booking_date__range=(start, end),
        status__in=('pending', 'hod_approved', 'confirmed'),
    ).exclude(status='pending', booking_source='hod_request').only(
        'room_key', 'campus_code', 'building_name', 'room_code', 'booking_date', 'from_time', 'to_time',
    )
    for booking in bookings:
        booking_room = catalog[1].get(booking.room_key) or cu._resolve_room(
            {'campus_code': booking.campus_code, 'building_name': booking.building_name,
             'room_number': booking.room_code}, catalog[1], catalog[2],
        )
        if booking_room and booking_room['key'] == room_key:
            bookings_by_day[booking.booking_date].append((cu._minutes(booking.from_time), cu._minutes(booking.to_time)))

    maintenance_by_day = window_map(start, end, {room_key}, dates=dates)
    end_hour = cu.TIME_END_AFTER_HOURS if params.get('after_hours') is True else cu.TIME_END_DEFAULT
    periods = []
    for day in dates:
        if day < now.date() or closures_on(day, room['campus']):
            continue
        for hour in range(cu.TIME_START_DEFAULT, end_hour):
            if day == now.date() and hour * 60 < cu._minutes(now.time()):
                continue
            first, last = hour * 60, (hour + 1) * 60
            occupied = any(begin < last and finish > first for begin, finish in schedules_by_day[day])
            occupied = occupied or any(begin < last and finish > first for begin, finish in bookings_by_day[day])
            occupied = occupied or any(
                cu._minutes(window.start) < last and cu._minutes(window.end) > first
                for window in maintenance_by_day.get((room_key, day), ())
            )
            if not occupied:
                periods.append({'date': day.isoformat(), 'start': f'{hour:02d}:00', 'end': f'{hour + 1:02d}:00'})
    return JsonResponse({'periods': periods, 'campus': room['campus_key'], 'room_code': room['room_code']})


def cohort_identity(row):
    program = row.get('course_code') or row.get('branch_code')
    section = row.get('section')
    batch = row.get('batch')
    return tuple(map(cu._normalise, (program, batch, section))) if program and section and batch else None


def edited_transfer_times(params, keys, chosen):
    changes = params.get('period_times')
    if not isinstance(changes, dict) or set(changes) - set(keys):
        raise ValueError('Enter timings only for the selected periods.')
    after_hours = params.get('after_hours') is True or any(
        original_end > time(cu.TIME_END_DEFAULT) for _, _, _, original_end, _ in chosen
    )
    earliest = time(cu.TIME_START_DEFAULT)
    latest = time(cu.TIME_END_AFTER_HOURS if after_hours else cu.TIME_END_DEFAULT)
    schedule = {}
    for key, (day, row, original_start, original_end, _) in zip(keys, chosen):
        if key not in changes:
            continue
        edit = changes[key]
        if not isinstance(edit, dict) or set(edit) != {'start', 'end'}:
            raise ValueError('Enter only a start and end time for each selected period.')
        start = parse_period(edit['start'], time.fromisoformat)
        end = parse_period(edit['end'], time.fromisoformat)
        label = f'{row["subject_code"] or row["subject_name"]} on {day:%d %b %Y}, {original_start:%H:%M}-{original_end:%H:%M}'
        if start.tzinfo or end.tzinfo or end <= start:
            raise ValueError(f'{label}: New End Time must be later than New Start Time.')
        original_duration = datetime.combine(day, original_end) - datetime.combine(day, original_start)
        if datetime.combine(day, end) - datetime.combine(day, start) > original_duration:
            raise ValueError(f'{label}: the new duration cannot exceed the original duration.')
        if not earliest <= start < end <= latest:
            raise ValueError(f'{label}: choose a time within {earliest:%H:%M}-{latest:%H:%M}.')
        if (start, end) != (original_start, original_end):
            schedule[key] = {'date': day.isoformat(), 'start': start.isoformat(), 'end': end.isoformat()}
    return schedule


class DestinationAvailabilityError(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__('\n'.join(issues.values()))


def transfer_week_schedules(catalog, dates, *, room_keys=None, faculty_ids=()):
    weeks = {day - timedelta(days=day.weekday()) for day in dates}
    overrides = defaultdict(list)
    for transfer in ClassroomTransfer.objects.active().during(min(weeks), max(weeks) + timedelta(days=6)):
        affected = {transfer.class_date, transfer.destination_date} - {None}
        for monday in {day - timedelta(days=day.weekday()) for day in affected} & weeks:
            overrides[monday].append(transfer)
    base, schedules = {}, {}
    for day in dates:
        term = cu.get_current_semester(day)
        monday = day - timedelta(days=day.weekday())
        key = term, monday
        if key not in schedules:
            # A moved occurrence can originate outside the rooms in scope.
            scoped = bool(room_keys) and not overrides[monday]
            base_key = term, scoped
            if base_key not in base:
                base[base_key] = cu._load_timetable(
                    term, catalog[1], catalog[2], room_keys=room_keys if scoped else None,
                    room_or_faculty_ids=faculty_ids if scoped else None,
                )
            schedules[key] = cu.apply_room_transfers(base[base_key], overrides[monday], catalog[1], week_start=monday)
    return {day: schedules[cu.get_current_semester(day), day - timedelta(days=day.weekday())] for day in dates}


def reschedule_plan(params, catalog, keys, chosen, source_room, now, destination_key=None, *,
                    period_rooms=None, review_rooms=None, review_issues=None, overlapping_sources=None,
                    period_issues=None):
    edits = params.get('schedule', {})
    if not isinstance(edits, dict) or set(edits) - set(keys):
        raise ValueError('Review the destination date and times for each selected class.')
    explicit_schedule = params.get('action') == 'validate_destination' or params.get('explicit_destination') is True
    if explicit_schedule and params.get('keep_schedule') is not True and set(edits) != set(keys):
        raise ValueError('Choose a destination date and time for every selected class.')
    campus = params.get('destination_campus') or source_room['campus_key']
    if not isinstance(campus, str) or not campus_classrooms(catalog[0], campus):
        raise ValueError('Choose a destination campus.')
    if destination_key and catalog[1].get(destination_key, {}).get('campus_key') != campus:
        raise ValueError('Choose a classroom on the destination campus.')
    assigned = {}
    available_terms = set(cu._load_semester_choices())
    for key, (day, _, start, end, _) in zip(keys, chosen):
        original = (day, start, end)
        edit = edits.get(key)
        if edit is not None:
            if not isinstance(edit, dict):
                raise ValueError('Enter a valid destination date and time.')
            day = parse_period(edit.get('date'), date.fromisoformat)
            start = parse_period(edit.get('start'), time.fromisoformat)
            end = parse_period(edit.get('end'), time.fromisoformat)
        if (start.tzinfo or end.tzinfo or start >= end or day < now.date()
                or (day - now.date()).days > 366
                or (day == now.date() and start < now.time() and (day, start, end) != original)
                or cu.get_current_semester(day) not in available_terms):
            raise ValueError(f'Choose a supported upcoming date and time for the destination period ({day:%d %b %Y}).')
        assigned[key] = (day, start, end)
    originals = {key: (day, start, end) for key, (day, _, start, end, _) in zip(keys, chosen)}
    rows = {key: row for key, (_, row, _, _, _) in zip(keys, chosen)}
    overlap = ''
    if period_rooms is None:
        room_slots = {}
        for key, (_, row, _, _, booking) in zip(keys, chosen):
            slot = key
            # Keep co-located timetable sections together when their schedule is unchanged.
            if booking is None and assigned[key] == originals[key] and row['subject_code'] not in ('', 'N/A'):
                slot = (assigned[key], row['room_key'], row['subject_code'], row['subject_name'])
            room_slots.setdefault(slot, key)
        ordered = sorted(room_slots.values(), key=assigned.__getitem__)
        for first_key, second_key in zip(ordered, ordered[1:]):
            first, second = assigned[first_key], assigned[second_key]
            if first[0] != second[0] or first[2] <= second[1]:
                continue
            periods = []
            for key in (first_key, second_key):
                row = rows[key]
                _, start, end = assigned[key]
                source = location_label(catalog[1][row['room_key']])
                periods.append(f'{row["subject_code"]} {row["subject_name"]} with {row["instructor_name"]} '
                               f'from {source} ({start:%H:%M}–{end:%H:%M})')
            overlap = (f'{second[0]:%d %b %Y}, {second[1]:%H:%M}: selected periods overlap in the destination classroom.\n'
                       f'{periods[0]} overlaps {periods[1]}.\n'
                       'Change a period’s time or deselect it and transfer it separately.')
            if params.get('keep_schedule') is not True or review_issues is None:
                raise ValueError(overlap)
            if overlapping_sources is not None:
                overlapping_sources.extend(dict.fromkeys(rows[key]['room_key'] for key in (first_key, second_key)))
            break

    suppressed = {(day, row.get('occurrence_key')) for day, row, _, _, booking in chosen if booking is None}
    bookings_moved = [booking.pk for *_, booking in chosen if booking is not None]
    days = sorted({day for day, _, _ in assigned.values()})
    bookings_by_day = defaultdict(list)
    split = params.get('destinations')
    chosen_rooms = set(split.values()) if isinstance(split, dict) and all(isinstance(key, str) for key in split.values()) else None
    scoped = params.get('scoped_availability') is True
    choices_only = scoped and params.get('action') == 'preview'
    allow_unknown_capacity = params.get('keep_schedule') is True and params.get('individual_rooms') is not True
    building = params.get('destination_building') if scoped or params.get('bulk') is True else None
    floor = params.get('destination_floor') if scoped else None
    candidates_in_scope = [room for room in campus_classrooms(catalog[0], campus)
                           if (not destination_key or room['key'] == destination_key)
                           and (not chosen_rooms or room['key'] in chosen_rooms)
                           and (not building or room['building_key'] == building)
                           and (not floor or (room['floor_code'] or 'Unrecorded') == floor)]
    candidate_keys = {room['key'] for room in candidates_in_scope}
    faculty_ids = {cu._normalise(row['instructor_id']) for row in rows.values()} - {'', 'NOT PROVIDED'}
    schedules = transfer_week_schedules(
        catalog, days, room_keys=candidate_keys if params.get('keep_schedule') is True else None, faculty_ids=faculty_ids,
    )
    schedule_by_day = {
        day: [(time.fromisoformat(item['exact_start']), time.fromisoformat(item['exact_end']), item)
              for item in schedules[day] if item['weekday'] == cu.DAYS[day.weekday()]
              and (day, item['occurrence_key']) not in suppressed]
        for day in days
    }
    for booking in availability_bookings(days, min(start for _, start, _ in assigned.values()),
                                         max(end for _, _, end in assigned.values()), bookings_moved):
        ids = (booking['teacher_id'],) if booking['teacher_id'] else (
            booking['booked_by__emp_id'], booking['booked_by__username'],
        )
        bookings_by_day[booking['booking_date']].append((booking, {value.casefold() for value in ids if value}))
    windows = window_map(days[0], days[-1], candidate_keys, dates=days, bounds_only=True)
    available_by_key, blocked = None, {}
    room_categories = {key: label for key, label, _ in cu.REPORT_CATEGORIES}
    faculty_conflicts = set()
    cohort_conflicts = set()
    unverified_faculty = set()
    for key, (_, row, _, _, _) in zip(keys, chosen):
        day, start, end = assigned[key]
        schedule = [item for begins, ends, item in schedule_by_day[day] if begins < end and ends > start]
        bookings = [(booking, ids) for booking, ids in bookings_by_day[day]
                    if booking['from_time'] < end and booking['to_time'] > start]
        faculty = cu._normalise(row['instructor_id'])
        cohort = None
        if params.get('keep_schedule') is not True and assigned[key] != originals[key]:
            cohort = cohort_identity(row)
        prefix = f'{day:%a, %d %b %Y}, {start:%H:%M}–{end:%H:%M}'
        if params.get('bulk') is True:
            prefix = f'{row["subject_code"]} {row["subject_name"]}, {prefix}'
        period_conflict = ''
        if faculty in ('', 'NOT PROVIDED') and (
            params.get('explicit_destination') is True or params.get('keep_schedule') is True or destination_key
        ):
            unverified_faculty.add(f'{prefix}: Faculty ID is missing for {row["instructor_name"] or row["subject_name"]}.')
            period_conflict = 'Faculty ID is missing.'
        for clash in schedule:
            if clash.get('room_transfer_hold'):
                continue
            same_faculty = faculty not in ('', 'NOT PROVIDED') and cu._normalise(clash['instructor_id']) == faculty
            same_cohort = cohort and cohort_identity(clash) == cohort
            if not same_faculty and not same_cohort:
                continue
            detail = (f'{prefix}: faculty or class conflict with {clash["subject_code"]} {clash["subject_name"]} '
                      f'({clash["instructor_name"]}, Room {clash["room_code"]}, {clash["building"]}, '
                      f'{clash["campus"]}, {clash["exact_start"][:5]}–{clash["exact_end"][:5]}).')
            (faculty_conflicts if same_faculty else cohort_conflicts).add(detail)
            period_conflict = 'Faculty or class has another scheduled period.'
        if faculty not in ('', 'NOT PROVIDED'):
            for booking, ids in bookings:
                if faculty.casefold() not in ids:
                    continue
                period_conflict = 'Faculty has another room booking.'
                faculty_conflicts.add(
                    f'{prefix}: {booking["teacher_name"] or row["instructor_name"]} is booked for '
                    f'{booking["subject_code"]} {booking["subject_name"] or booking["title"]} in Room {booking["room_code"]}, '
                    f'{booking["from_time"]:%H:%M}–{booking["to_time"]:%H:%M}.'
                )
        candidates = availability(
            catalog, {'campus': campus}, {'room_key': '', 'occurrence_key': ''}, day, start, end,
            schedules=schedule, restoring=True, explain=not choices_only, candidate_rooms=candidates_in_scope,
            bookings=[booking for booking, _ in bookings], windows=windows,
        )
        eligible = {}
        for item in candidates:
            room_meta = catalog[1][item['key']]
            capacity = room_meta['capacity'] if (room_meta['capacity'] or 0) > 0 else None
            unchanged = item['key'] == row['room_key'] and (day, start, end) == originals[key]
            if review_rooms is not None and capacity:
                review_rooms[item['key']] = {**item, 'capacity': capacity}
            if item['state'] == 'Available' and not unchanged and (
                capacity is not None or allow_unknown_capacity
            ):
                category = {'l1': 'L1', 'l2': 'L2', 'lab': 'Lab'}.get(room_meta['category_key'])
                eligible[item['key']] = {**item, 'capacity': capacity, 'category': category or room_categories.get(
                    room_meta['report_category_key'], room_meta['category_label'],
                )}
                continue
            if choices_only:
                continue
            reason = 'Original classroom' if unchanged else item['state']
            if reason == 'Available':
                reason = 'Capacity not recorded'
            if reason == 'Occupied':
                reason = item.get('conflict') or reason
            if reason == 'Under maintenance' and destination_key:
                details = [f'{window.start:%H:%M}–{window.end:%H:%M}'
                           for window in windows.get((destination_key, day), ())
                           if window.start < end and window.end > start]
                if details:
                    reason += ' · ' + ', '.join(details)
            conflict = blocked.setdefault(item['key'], {
                'key': item['key'], 'room': item['label'], 'periods': [],
                'building': item['building'], 'floor': item['floor'],
            })
            conflict['periods'].append(f'{prefix}: {reason}')
        if period_rooms is not None:
            period_rooms[key] = eligible
        if period_issues is not None and period_conflict:
            period_issues[key] = period_conflict
        available_by_key = eligible if available_by_key is None else {
            room_key: item for room_key, item in available_by_key.items() if room_key in eligible
        }
    issues = {}
    if faculty_conflicts:
        issues['faculty'] = ('Faculty availability conflict. Faculty is already scheduled during this period. '
                             'Please select another time.\n' + '\n'.join(sorted(faculty_conflicts)))
    if unverified_faculty:
        missing = 'Faculty availability could not be verified.\n' + '\n'.join(sorted(unverified_faculty))
        issues['faculty'] = '\n'.join(filter(None, (issues.get('faculty'), missing)))
    if cohort_conflicts:
        issues['class'] = 'The class has another scheduled subject during this period.\n' + '\n'.join(sorted(cohort_conflicts))
    if destination_key and not available_by_key:
        conflict = blocked.get(destination_key, {})
        issues['room'] = 'Destination room is not available during this period.\n' + '\n'.join(conflict.get('periods', []))
    if overlap:
        issues['room'] = overlap
        available_by_key = {}
    if review_issues is not None:
        review_issues.update(issues)
    elif issues:
        raise DestinationAvailabilityError(issues)
    return assigned, list((available_by_key or {}).values()), list(blocked.values())


def validate_assignments(keys, chosen, assigned, destinations, check_schedule):
    occupied = {}
    for key, (_, row, _, _, _) in sorted(zip(keys, chosen), key=lambda item: assigned[item[0]]):
        day, start, end = assigned[key]
        resources = [('classroom', destinations[key])]
        if check_schedule:
            faculty = cu._normalise(row['instructor_id'])
            cohort = cohort_identity(row)
            if faculty not in ('', 'NOT PROVIDED'):
                resources.append(('faculty', faculty))
            if cohort:
                resources.append(('class', cohort))
        for kind, resource in resources:
            slot = day, kind, resource
            if slot in occupied and occupied[slot] > start:
                raise ValueError(f'{day:%d %b %Y}, {start:%H:%M}: {row["subject_code"]} {row["subject_name"]}: '
                                 f'selected periods overlap for the same {kind}.')
            occupied[slot] = end



def selected_transfer(request, params, catalog, campus, now):
    if params.get('action') == 'rooms':
        campuses = {room['campus_key'] for room in catalog[0]
                    if not campus or campus_code(room['campus_key']) == campus}
        rooms = [room for code in campuses for room in campus_classrooms(catalog[0], code)]
        return JsonResponse({'today': now.date().isoformat(), 'rooms': [
            {'key': room['key'], 'label': location_label(room)}
            for room in sorted(rooms, key=location_label)
        ]})
    source_key = params.get('from_room')
    room = catalog[1].get(source_key) if isinstance(source_key, str) else None
    if params.get('action') == 'faculty_periods':
        return faculty_periods(params, catalog, room, campus, now)
    if params.get('action') == 'maintenance_periods':
        return maintenance_periods(params, catalog, room, campus, now)
    if params.get('action') == 'range_periods':
        return range_periods(params, catalog, room, campus, now)
    flow = params.get('flow')
    action = params.get('action')
    maintenance = None
    maintenance_keys = set()
    if (flow == 'timetable' and params.get('reason') in TRANSFER_REASONS
            and (action == 'maintenance_preview' or (action == 'save' and 'maintenance' in params))):
        entries = params.get('selected')
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            raise ValueError('Select the original classroom.')
        sources = {item.get('room') for item in entries if isinstance(item.get('room'), str)}
        if not sources and not entries and isinstance(source_key, str):
            sources.add(source_key)
        if len(sources) != 1 or any(item.get('room') not in sources for item in entries):
            raise ValueError('Schedule maintenance for one original classroom at a time.')
        original = catalog[1].get(next(iter(sources)))
        if not original or (campus and campus_code(original['campus_key']) != campus):
            raise ValueError('Choose an original classroom on your campus.')
        maintenance = transfer_schedule(params.get('maintenance'), params['reason'], original, catalog, now,
                                        allow_handoff=role(request.user) in CLASSROOM_OPERATOR_ROLES, require_description=action == 'save')
        _, rooms, windows = maintenance
        validate_conflicts(windows, rooms, None)
        dates = sorted({day for day, _, _ in windows})
        affected = source_periods_for_rooms(catalog, {original['key']: original}, dates, now, include_approved=True)
        by_day = defaultdict(list)
        for day, start, end in windows:
            by_day[day].append((start, end))
        logical = set()
        expanded = {item['key']: item for item in entries if isinstance(item.get('key'), str)}
        if len(expanded) != len(entries):
            raise ValueError('Review the selected transfer periods.')
        for key in [*expanded, *(key for key in affected if key not in expanded)]:
            if key not in affected:
                continue
            day, row, start, end, booking = affected[key]
            identity = (day.isoformat(), booking.pk if booking else row['occurrence_key'])
            if identity not in logical and any(start < close and end > opening for opening, close in by_day[day]):
                logical.add(identity)
                maintenance_keys.add(key)
                expanded[key] = {'key': key, 'room': original['key']}
        unresolved = [
            item for item in affected_bookings(rooms, windows, catalog) if item['blocking']
            and (item['date'], item.get('occurrence', item['reference'])) not in logical
        ]
        if unresolved:
            details = '; '.join(f"{item['date']} {item['start']}–{item['end']} "
                                f"{item.get('subject') or item['faculty'] or item['status']}" for item in unresolved[:5])
            raise ValueError(f'Some affected schedules cannot be moved by this transfer: {details}.')
        if not expanded:
            raise ValueError('No classes or approved bookings overlap. Use Manage Classroom Maintenance to schedule the empty room.')
        if params.get('destination_campus') and campus and campus_code(params['destination_campus']) != campus:
            raise ValueError('Choose destination classrooms on your campus.')
        params = {**params, 'selected': list(expanded.values()), 'keep_schedule': True}
        if action == 'save' and not isinstance(params.get('destinations'), dict):
            reviewed = params.get('reviewed_periods')
            if (not isinstance(reviewed, list) or any(not isinstance(key, str) for key in reviewed)
                    or set(reviewed) != set(expanded)):
                raise ValueError('The affected periods changed. Review maintenance availability again.')
    if flow == 'timetable':
        entries = params.get('selected')
        if isinstance(entries, list) and len(entries) > 1000:
            raise ValueError('Select at most 1,000 periods per transfer. Narrow the date range or search for a faculty member.')
        if (not isinstance(entries, list) or not entries
                or any(not isinstance(item, dict) or not isinstance(item.get('room'), str)
                       or not isinstance(item.get('key'), str) for item in entries)):
            raise ValueError('Select timetable periods before proceeding.')
        by_room = {}
        keys = []
        for item in entries:
            key = item['key']
            day = parse_period(key.partition(':')[0], date.fromisoformat)
            keys.append(key)
            by_room.setdefault(item['room'], set()).add(day)
        room = catalog[1].get(entries[0]['room'])
        if not room or (campus and campus_code(room['campus_key']) != campus):
            raise ValueError('Choose source classrooms on your campus.')
        if any(key not in catalog[1] or catalog[1][key]['campus_key'] != room['campus_key'] for key in by_room):
            raise ValueError('Choose source classrooms on the same campus.')
        if params.get('range_selection') is True and set(by_room) != {source_key}:
            raise ValueError('Select custom date range periods from the open classroom only.')
        dates = sorted(set().union(*by_room.values()))
        if dates[0] < now.date() or (dates[-1] - now.date()).days > 366:
            raise ValueError('Choose upcoming periods within the next year.')
        periods = source_periods_for_rooms(catalog, {key: catalog[1][key] for key in by_room}, dates, now,
                                           include_approved=maintenance is not None)
        stale_keys = [item['key'] for item in entries
                      if item['key'] not in periods or periods[item['key']][1]['room_key'] != item['room']]
        if stale_keys:
            if params.get('bulk') is True:
                return JsonResponse({'error': 'Selected classes changed. Go back and review the timetable.',
                                     'assignment_errors': dict.fromkeys(stale_keys, 'Class is no longer selectable.')},
                                    status=400)
            raise ValueError('One or more selected periods changed. Review the timetable and select them again.')
    else:
        if not room or (campus and campus_code(room['campus_key']) != campus):
            raise ValueError('Choose a source classroom on your campus.')
        dates = selection_dates(params, now.date())
        periods = source_periods(catalog, room, dates, now)
        keys = params.get('selected')

    def display(period_id):
        return display_source_period(period_id, periods[period_id], catalog[1])

    if flow != 'timetable' and params.get('action') == 'periods':
        return JsonResponse({'dates': [day.isoformat() for day in dates],
                             'periods': [display(key) for key in periods]})

    if (not isinstance(keys, list) or not keys or any(not isinstance(key, str) or key not in periods for key in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError('One or more periods are no longer selectable. Go back and refresh the timetable.')
    chosen = [periods[key] for key in keys]
    logical_sessions = {(day, row.get('occurrence_key', f'booking-{row["id"]}')) for day, row, _, _, _ in chosen}
    if len(logical_sessions) != len(chosen):
        raise ValueError('Select each shared timetable period only once.')
    if ((flow == 'single' and len(chosen) != 1) or (flow == 'periods' and len(chosen) < 2)
            or (flow == 'days' and len({item[0] for item in chosen}) < 2)):
        raise ValueError('Select the required number of periods and dates for this transfer type.')
    sessions = [item[:4] for item in chosen]
    is_custom = params.get('range_selection') is True
    keep_schedule = flow == 'timetable' and params.get('keep_schedule') is True
    if keep_schedule and params.get('schedule'):
        raise ValueError('Room transfers keep the selected dates and times.')
    if 'period_times' in params or 'change_time' in params:
        if not keep_schedule:
            raise ValueError('Time changes must use the selected timetable dates.')
        if 'change_time' in params:
            raise ValueError('Edit timings separately for each selected period.')
        schedule = edited_transfer_times(params, keys, chosen)
        params = params.copy()
        params['schedule'] = schedule
    changed_schedule = (
        keep_schedule or bool(params.get('schedule')) or (flow == 'timetable' and params.get('action') == 'save')
        or bool(params.get('destination_campus') and params.get('destination_campus') != room['campus_key'])
    )
    action = params.get('action')
    source_capacities = {row['room_key']: catalog[1][row['room_key']]['capacity'] for _, row, _, _ in sessions}
    if action == 'maintenance_preview' and maintenance:
        per_period = None if params.get('single_destination') is True else {}
        issues = {}
        assigned, common_rooms, conflicts = reschedule_plan(
            params, catalog, keys, chosen, room, now, period_rooms=per_period, review_issues=issues,
        )
        known_count = max((row.get('student_count') or 0 for _, row, _, _ in sessions), default=0)
        result = []
        for key in sorted(keys, key=assigned.__getitem__):
            day, start, end = assigned[key]
            period = display(key)
            period.update(affected=key in maintenance_keys, current=day == now.date() and start <= now.time() < end)
            if per_period is not None:
                period.update(rooms=[item for item in per_period[key].values() if item['key'] != room['key']],
                              conflicts=[f"{item['room']}: {detail}" for item in conflicts for detail in item['periods']
                                         if detail.startswith(f'{day:%a, %d %b %Y}, {start:%H:%M}–{end:%H:%M}')][:20])
            result.append(period)
        return JsonResponse({'periods': result, 'validation_issues': issues,
                             'source': location_label(room),
                             'rooms': [item for item in common_rooms if item['key'] != room['key']
                                       and (item['capacity'] is None or item['capacity'] >= known_count)],
                             'buildings': destination_filters(catalog, params.get('destination_campus') or room['campus_key']),
                             'needs_count': any(item['student_count'] is None for item in result)})
    if flow == 'timetable' and action == 'source_summary':
        return JsonResponse({
            'periods': [display(key) for key in sorted(keys, key=lambda key: (periods[key][0], periods[key][2], key))],
            'today': now.date().isoformat(),
            'campus': room['campus_key'], 'campuses': sorted({item['campus_key'] for item in catalog[0]}),
            'needs_count': any(row.get('student_count') is None for _, row, _, _ in sessions),
        })
    if flow == 'timetable' and action == 'validate_destination':
        destination_key = params.get('room')
        if not isinstance(destination_key, str) or not destination_key:
            raise ValueError('Choose a destination classroom.')
        assigned, destinations, _ = reschedule_plan(
            params, catalog, keys, chosen, room, now, destination_key,
        )
        capacity = destinations[0]['capacity']
        count = params.get('student_count')
        needs_count = any(row.get('student_count') is None for _, row, _, _ in sessions)
        if needs_count and (type(count) is not int or not 1 <= count <= 99999):
            raise ValueError('Enter the highest class headcount.')
        if capacity is not None and any(
            (row.get('student_count') if row.get('student_count') is not None else count) > capacity
            for _, row, _, _ in sessions
        ):
            raise ValueError('Enter the highest class headcount and choose a classroom with enough seats.')
        return JsonResponse({'room': destinations[0]['label'], 'faculty_available': True, 'room_available': True,
                             'source_capacities': source_capacities,
                             'schedule': {key: {'date': day.isoformat(), 'start': start.isoformat(), 'end': end.isoformat()}
                                          for key, (day, start, end) in assigned.items()}})
    if params.get('explicit_destination') is True and not changed_schedule:
        raise ValueError('Choose the destination schedule before proceeding.')
    split = params.get('destinations')
    bulk = flow == 'timetable' and params.get('bulk') is True and maintenance is None
    split_review = action == 'validate_bulk' and flow == 'timetable' and keep_schedule and split is not None
    individual_rooms = flow == 'timetable' and keep_schedule and params.get('individual_rooms') is True
    destination_campus = params.get('destination_campus') or room['campus_key']
    building = params.get('destination_building')
    floor = params.get('destination_floor')
    scoped_preview = individual_rooms and action == 'preview' and params.get('scoped_availability') is True
    if scoped_preview:
        buildings = destination_filters(catalog, destination_campus)
        if not building and not floor:
            return JsonResponse({
                'periods': [display(key) for key in keys], 'campus': destination_campus,
                'campuses': sorted({item['campus_key'] for item in catalog[0]}), 'buildings': buildings,
                'needs_count': any(row.get('student_count') is None for _, row, _, _ in sessions),
                'rooms': [], 'period_rooms': {}, 'validation_issues': {}, 'overlapping_sources': [],
            })
        if not any(item['key'] == building and (not floor or floor in item['floors']) for item in buildings):
            raise ValueError('Choose a building and floor on the destination campus.')
    if bulk:
        buildings = destination_filters(catalog, destination_campus)
        if not keep_schedule or (not building and action != 'preview') or (
            building and not any(item['key'] == building for item in buildings)
        ):
            raise ValueError('Choose a building on the destination campus.')
        if action in ('validate_bulk', 'save') and split is None:
            raise ValueError('Assign a destination classroom to every selected period.')
    if split is not None and (flow != 'timetable' or action not in ('save', 'validate_bulk') or not isinstance(split, dict)
                              or set(split) != set(keys) or any(not isinstance(value, str) or not value
                                                               for value in split.values())):
        raise ValueError('Assign a destination classroom to every selected period.')
    overlap = ''
    if (is_custom or flow == 'timetable') and not changed_schedule:
        chronological = sorted(sessions, key=lambda item: (item[0], item[2], item[3]))
        for first, second in zip(chronological, chronological[1:]):
            if first[0] == second[0] and first[3] > second[2]:
                day, row, start, end = second
                other = first[1]
                other_room = catalog[1][other['room_key']]['room_code']
                overlap = (f'{day:%d %b %Y}: {other["subject_code"]} in Room {other_room} '
                           f'({first[2]:%H:%M}–{first[3]:%H:%M}) overlaps {row["subject_code"]} in '
                           f'Room {catalog[1][row["room_key"]]["room_code"]} ({start:%H:%M}–{end:%H:%M}). '
                           'Change one schedule or deselect a period to use one destination room.')
                if action != 'preview' and split is None:
                    raise ValueError(overlap)
                break
    days = sorted({item[0] for item in sessions})
    schedules = transfer_week_schedules(catalog, days) if not changed_schedule or action == 'destination_schedule' else {}
    plan = (flow, days[0], days[-1], sessions, schedules, None)
    source = sessions[0][1]
    known_count = max((row.get('student_count') or 0 for _, row, _, _ in sessions), default=0)
    needs_count = any(row.get('student_count') is None for _, row, _, _ in sessions)
    campuses = sorted({item['campus_key'] for item in catalog[0]})
    if params.get('action') == 'destination_schedule' and flow == 'timetable':
        key = params.get('room')
        destination = catalog[1].get(key) if isinstance(key, str) else None
        destination_campus = params.get('destination_campus') or room['campus_key']
        if not destination or destination['campus_key'] != destination_campus:
            raise ValueError('Choose a classroom on the destination campus.')
        edited = params.get('schedule') or {}
        if edited:
            assigned, _, _ = reschedule_plan(params, catalog, keys, chosen, room, now, key)
            slots = list(assigned.values())
        else:
            if changed_schedule:
                reschedule_plan(params, catalog, keys, chosen, room, now, key)
            else:
                plan_destinations(catalog, source, plan, key)
            slots = [(day, start, end) for day, _, start, end in sessions]
        by_date = {}
        for day, start, end in slots:
            by_date.setdefault(day, []).append((start, end))
        return JsonResponse({'days': [
            destination_schedule(catalog, schedules[day] if day in schedules else cu._load_timetable(
                cu.get_current_semester(day), catalog[1], catalog[2], week_start=day,
            ), by_date[day], day, key)
            for day in sorted(by_date)
        ]})
    if params.get('action') == 'preview':
        conflicts = [] if is_custom or flow == 'timetable' else None
        review = keep_schedule or params.get('explicit_destination') is True
        review_rooms = {} if review and not keep_schedule else None
        review_issues = {} if review else None
        period_issues = {} if bulk else None
        overlapping_sources = []
        per_period = {} if bulk or individual_rooms or (flow == 'timetable' and len(keys) > 1 and not review) else None
        if bulk and not building:
            return JsonResponse({'periods': [display(key) for key in keys], 'campus': destination_campus,
                                 'campuses': campuses, 'buildings': buildings, 'needs_count': needs_count,
                                 'validation_issues': {}, 'period_rooms': {}, 'rooms': []})
        if changed_schedule:
            assigned, destinations, conflicts = reschedule_plan(
                params, catalog, keys, chosen, room, now, period_rooms=per_period, review_rooms=review_rooms,
                review_issues=review_issues, overlapping_sources=overlapping_sources, period_issues=period_issues,
            )
            if bulk or individual_rooms:
                overlap = ''
            elif per_period is not None:
                try:
                    validate_assignments(keys, chosen, assigned, dict.fromkeys(keys, ''), True)
                except ValueError as error:
                    overlap = str(error)
                    destinations = []
        elif per_period is not None:
            available_by_slot = {}
            destinations = plan_destinations(catalog, source, plan, partial_conflicts=conflicts,
                                             period_rooms=available_by_slot)
            per_period = {
                key: available_by_slot[(day, row['room_key'], start, end)]
                for key, (day, row, start, end, _) in zip(keys, chosen)
            }
            if overlap:
                destinations = []
        elif overlap:
            destinations = []
        else:
            destinations = plan_destinations(catalog, source, plan, partial_conflicts=conflicts)
        period_options = {
            key: [item for item in per_period[key].values()
                  if item['capacity'] is None or item['capacity'] >= (row.get('student_count') or 0)]
            for key, (_, row, _, _, _) in zip(keys, chosen)
        } if per_period is not None else {}
        if conflicts is not None and known_count:
            conflicts.extend({'room': item['label'], 'periods': [
                f'Capacity {item["capacity"]}. At least {known_count} seats are required.',
            ]} for item in destinations if item['capacity'] is not None and item['capacity'] < known_count)
        if review_rooms is not None:
            available_keys = {item['key'] for item in destinations}
            destinations = [{**item, 'available': key in available_keys} for key, item in review_rooms.items()]
        available_rooms = [item for item in destinations if item['capacity'] is None or item['capacity'] >= known_count]
        if scoped_preview:
            if not floor:
                capacities = {}
                for item in available_rooms:
                    current, capacity = capacities.get(item['floor'], 0), item['capacity']
                    capacities[item['floor']] = None if current is None or capacity is None else max(current, capacity)
                return JsonResponse({'floor_capacities': capacities, 'validation_issues': review_issues or {},
                                     'source_capacities': source_capacities})
            room_options = {key: item for choices in per_period.values() for key, item in choices.items()}
            return JsonResponse({
                'room_options': room_options,
                'room_keys': [item['key'] for item in available_rooms],
                'period_room_keys': {key: list(choices) for key, choices in per_period.items()},
                'validation_issues': review_issues or {},
                'source_capacities': source_capacities,
            })
        destination_campus = params.get('destination_campus') or room['campus_key']
        return JsonResponse({'periods': [display(key) for key in keys],
                             'campus': destination_campus, 'campuses': campuses,
                             'buildings': destination_filters(catalog, destination_campus) if keep_schedule else [],
                             'today': now.date().isoformat(),
                             'schedule_warning': overlap,
                             'overlapping_sources': overlapping_sources,
                             'validation_issues': review_issues or {},
                             'period_issues': period_issues or {},
                             'conflicts': conflicts or [], 'period_rooms': period_options,
                             'needs_count': needs_count, 'rooms': available_rooms})
    if action != 'save' and not split_review:
        raise ValueError('Choose a transfer action.')
    reason, remarks = params.get('reason'), params.get('remarks', '')
    if action == 'save' and (reason not in REASONS or not isinstance(remarks, str) or len(remarks) > 1000):
        raise ValueError('Choose a reason and enter up to 1,000 characters of remarks.')
    if reason == 'Other' and not remarks.strip():
        raise ValueError('Enter remarks when choosing Other.')
    count = params.get('student_count')
    if split is not None:
        if changed_schedule:
            per_period = {}
            assigned, _, conflicts = reschedule_plan(
                params, catalog, keys, chosen, room, now, period_rooms=per_period,
            )
            conflicts_by_room = {item['room']: item['periods'] for item in conflicts}
            assignment_issues = {}
            floor = params.get('destination_floor')
            for key, destination_key in split.items():
                option = per_period[key].get(destination_key)
                if (not option or (building and option['building'] != building)
                        or (floor and option['floor'] != floor)):
                    day, start, end = assigned[key]
                    target = catalog[1].get(destination_key)
                    reasons = conflicts_by_room.get(location_label(target), []) if target else []
                    message = (f'{day:%d %b %Y}, {start:%H:%M}–{end:%H:%M}: destination unavailable. '
                               + '\n'.join(reasons))
                    if not (bulk or individual_rooms):
                        raise ValueError(message)
                    assignment_issues[key] = message
            if assignment_issues:
                return JsonResponse({'error': 'Some destinations are no longer available.',
                                     'assignment_errors': assignment_issues}, status=400)
        else:
            assigned = {key: (day, start, end) for key, (day, _, start, end, _) in zip(keys, chosen)}
            per_period = {}
            for key, (day, row, start, end, _) in zip(keys, chosen):
                destination_key = split[key]
                slot_plan = (flow, day, day, [(day, row, start, end)], schedules, None)
                per_period[key] = {destination_key: plan_destinations(catalog, row, slot_plan, destination_key)[0]}
        validate_assignments(keys, chosen, assigned, split, changed_schedule)
        destinations_by_period = {key: per_period[key][split[key]] for key in keys}
    else:
        destination_key = params.get('room')
        if not isinstance(destination_key, str) or not destination_key:
            raise ValueError('Choose a destination classroom.')
        if changed_schedule:
            assigned, destinations, _ = reschedule_plan(
                params, catalog, keys, chosen, room, now, destination_key,
            )
            destination = destinations[0]
        else:
            assigned = {key: (day, start, end) for key, (day, _, start, end, _) in zip(keys, chosen)}
            destination = plan_destinations(catalog, source, plan, destination_key)[0]
        destinations_by_period = dict.fromkeys(keys, destination)
    capacity_issues = {}
    for key, (day, row, start, _, _) in zip(keys, chosen):
        capacity = destinations_by_period[key]['capacity']
        required = row.get('student_count')
        label = f'{row["subject_code"]} {row["subject_name"]}, {day:%d %b %Y}, {start:%H:%M}'
        if required is None and (type(count) is not int or not 1 <= count <= 99999):
            raise ValueError(f'{label}: enter the highest class headcount.')
        if (bulk and capacity is None) or (capacity is not None and (required if required is not None else count) > capacity):
            if not (bulk or individual_rooms):
                raise ValueError(f'{label}: choose a classroom with enough seats for every selected period.')
            capacity_issues[key] = 'Choose a classroom with enough verified seats.'
    if capacity_issues:
        return JsonResponse({'error': 'Some destinations do not have enough verified seats.',
                             'assignment_errors': capacity_issues}, status=400)
    if action == 'validate_bulk':
        return JsonResponse({'valid': True, 'source_capacities': source_capacities})
    destination_keys = {item['key'] for item in destinations_by_period.values()}
    if maintenance and room['key'] in destination_keys:
        raise ValueError('Choose a destination outside the original classroom scheduled for maintenance.')
    actor = request.user.get_full_name() or request.user.get_username()
    all_dates = days + [day for day, _, _ in assigned.values()]
    group = ClassroomTransferRequest.objects.create(
        status='completed', transfer_type='immediate', effective_date=min(all_dates), end_date=max(all_dates),
        faculty_id=source['instructor_id'], faculty_name=source['instructor_name'],
        subject=source['subject_name'], campus=room['campus'],
        destination_key=next(iter(destination_keys)) if len(destination_keys) == 1 else '',
        initiated_by=request.user, confirmed_at=now,
        data={'scope': 'range' if is_custom else flow,
              'label': 'Custom date range' if is_custom else SELECTION_FLOWS.get(flow, 'Selected timetable periods'),
              'session_count': len(sessions),
              'reason': reason, 'remarks': remarks, 'transferred_by': actor, 'transferred_by_role': role(request.user)},
    )
    booking_sessions = []
    for key, (day, row, start, end, booking) in zip(keys, chosen):
        destination = destinations_by_period[key]
        destination_key = destination['key']
        target = catalog[1][destination_key]
        new_day, new_start, new_end = assigned[key]
        rescheduled = (day, start, end) != (new_day, new_start, new_end)
        original = catalog[1][row['room_key']]
        if booking is not None:
            booking_sessions.append({
                'booking_id': booking.pk, 'date': day.isoformat(), 'start': start.isoformat(),
                'end': end.isoformat(), 'subject_code': row['subject_code'], 'subject': row['subject_name'],
                'faculty': row['instructor_name'], 'faculty_id': row['instructor_id'],
                'student_count': row.get('student_count') or count,
                'new_date': new_day.isoformat(), 'new_start': new_start.isoformat(), 'new_end': new_end.isoformat(),
                'original_semester': booking.semester_flag, 'original_duration': booking.duration_hours,
                'department': booking.requester_department,
                'from_room': original['key'], 'to_room': destination_key,
                'original': location_label(original), 'destination': destination['label'],
            })
            booking.room_key, booking.room_code = destination_key, target['room_code']
            booking.campus_code, booking.building_name = target['campus'], target['building']
            fields = ['room_key', 'room_code', 'campus_code', 'building_name', 'modified_at']
            if rescheduled:
                booking.booking_date, booking.from_time, booking.to_time = new_day, new_start, new_end
                booking.semester_flag = cu.get_current_semester(new_day)
                booking.duration_hours = (cu._minutes(new_end) - cu._minutes(new_start) + 59) // 60
                fields += ['booking_date', 'from_time', 'to_time', 'semester_flag', 'duration_hours']
            booking.save(update_fields=fields)
            audit(booking, request.user, role(request.user), 'Room transferred', booking.status,
                  f'{location_label(original)} → {destination["label"]}. {reason}. {remarks}')
        else:
            ClassroomTransfer.objects.create(
                request=group, occurrence_key=cu.exact_transfer_key(row), master_timetable_id=row['id'],
                class_date=day, from_time=start, to_time=end, faculty_id=row['instructor_id'],
                destination_date=new_day if rescheduled else None,
                destination_start=new_start if rescheduled else None, destination_end=new_end if rescheduled else None,
                schedule_snapshot=row,
                faculty_name=row['instructor_name'], subject_code=row['subject_code'], subject_name=row['subject_name'],
                original_room_key=original['key'], destination_room_key=destination_key,
                original_location=location_label(original), destination_location=destination['label'], purpose=reason,
                remarks=remarks, transferred_by=request.user, transferred_by_role=role(request.user),
                transferred_by_label=actor, student_count=row.get('student_count') or count,
            )
    if booking_sessions:
        group.data['booking_sessions'] = booking_sessions
        group.save(update_fields=['data', 'updated_at'])
    maintenance_id = save_linked_maintenance(maintenance, group, catalog, request.user) if maintenance else None
    if role(request.user) in CLASSROOM_OPERATOR_ROLES:
        from .classroom_email import transfer_email
        from .room_transfer_history import session

        periods = booking_sessions + [session(item) for item in group.occurrences.all()]
        transfer_email(f'group:{group.pk}', request.user, '. '.join(filter(None, (reason, remarks))), periods)
        if maintenance_id:
            from .classroom_email import maintenance_email
            from .models import ClassroomMaintenance

            maintenance_email(ClassroomMaintenance.objects.get(pk=maintenance_id), request.user, periods, catalog[1])
    subjects = {(row['subject_code'] or row['subject_name']) for _, row, _, _ in sessions}
    destination_label = destinations_by_period[keys[0]]['label'] if len(destination_keys) == 1 else f'{len(destination_keys)} classrooms'
    message = f'{len(chosen)} selected periods moved to {destination_label}.'
    if maintenance_id:
        message += f' Maintenance #{maintenance_id} scheduled.'
    return JsonResponse({'message': message, 'maintenance_id': maintenance_id, 'transfer_id': group.pk,
                         'destination': target['room_code'] if len(destination_keys) == 1 else '',
                         'destination_count': len(destination_keys), 'period_count': len(chosen), 'date_count': len(days),
                         'subject': next(iter(subjects)) if len(subjects) == 1 else '',
                         'actor': actor, 'actor_role': role(request.user),
                         'schedule': {key: {'date': day.isoformat(), 'start': start.isoformat(), 'end': end.isoformat()}
                                      for key, (day, start, end) in assigned.items()}})


@transfer_access
@require_http_methods(['GET', 'POST'])
def running_transfer(request):
    try:
        user_role = role(request.user)
        campus = campus_code(request.user.campus) if user_role in ('HOSPITALITY', 'ADMIN', 'CAMPUS_ADMIN') else None
        if campus == '':
            return JsonResponse({'error': 'Your HOSPITALITY account needs an assigned campus to transfer classes.'}, status=403)
        if request.GET.get('selection') == '1':
            params = json.loads(request.body) if request.method == 'POST' else request.GET
            if not isinstance(params, (dict, QueryDict)):
                raise ValueError('Invalid transfer details.')
            if params.get('action') == 'save':
                if request.method != 'POST':
                    return JsonResponse({'error': 'Submit the transfer using POST.'}, status=405)
                with transaction.atomic():
                    lock_bookings()
                    return selected_transfer(request, params, cu._load_room_catalog(), campus, local_now())
            return selected_transfer(request, params, cu._load_room_catalog(), campus, local_now())
        if request.method == 'GET':
            now = local_now()
            query = request.GET
            if 'employee_search' in query or ('employee' in query and 'subject' not in query):
                return JsonResponse(faculty_selection(query, now.date(), campus))
            catalog = cu._load_room_catalog()
            schedule, running = running_classes(catalog, now, campus)
            if 'employee' in query and 'subject' in query:
                employee = cu._normalise(query['employee'])
                subject = json.loads(query['subject'])
                active = {cu.exact_transfer_key(row) for row in running}
                matches = [
                    {**source_details(row, catalog[1][row['room_key']], now.date()),
                     'running': cu.exact_transfer_key(row) in active,
                     'status': class_status(row, now, cu.exact_transfer_key(row) in active)}
                    for row in schedule
                    if row['weekday'] == cu.DAYS[now.weekday()] and row['room_key'] in catalog[1]
                    and (not campus or campus_code(catalog[1][row['room_key']]['campus_key']) == campus)
                    and cu._normalise(row['instructor_id']) == employee
                    and [row['subject_code'], row['subject_name']] == subject
                ]
                matches.sort(key=lambda item: (not item['running'], item['start'], item['location']))
                return JsonResponse({'classes': matches, 'checked_at': now.strftime('%H:%M')})
            room_key = request.GET.get('room')
            selected = request.GET.get('source')
            sources = [source_details(row, catalog[1][row['room_key']], now.date()) for row in running
                       if (not room_key or row['room_key'] == room_key)
                       and (not selected or cu.exact_transfer_key(row) == selected)]
            row = next((row for row in running if cu.exact_transfer_key(row) == selected), None) if sources else None
            if selected and row is None:
                raise ValueError('This class is no longer running in its original classroom.')
            plan = transfer_plan(query, catalog, row, schedule, now) if row else None
            if 'destination' in query:
                destination = query['destination']
                if not plan or not destination:
                    raise ValueError('This destination is no longer available for the selected transfer.')
                plan_destinations(catalog, row, plan, destination)
                scope, start, _, sessions, schedules, window = plan
                daily = []
                for day, daily_schedule in schedules.items():
                    periods = [window] if window and day == start else [
                        (begin, finish) for session_date, _, begin, finish in sessions if session_date == day
                    ]
                    daily.append(destination_schedule(catalog, daily_schedule, periods, day, destination))
                return JsonResponse(daily[0] if scope == 'class' else {'days': daily})
            return JsonResponse({'sources': sources, 'date': now.date().isoformat(),
                                 'rooms': plan_destinations(catalog, row, plan) if plan else [],
                                 'plan': plan_details(plan, catalog[1]) if plan else None,
                                 'room_filters': destination_filters(catalog, catalog[1][row['room_key']]['campus_key']) if row else []})

        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError('Invalid transfer details.')
        reason, remarks = payload.get('reason'), payload.get('remarks', '')
        if reason not in REASONS:
            raise ValueError('Select a transfer reason.')
        if reason in TRANSFER_REASONS:
            raise ValueError('Open Room Transfer from the classroom timetable to schedule linked maintenance.')
        if not isinstance(remarks, str) or len(remarks) > 1000:
            raise ValueError('Remarks must be 1,000 characters or fewer.')
        remarks = remarks.strip()
        if reason == 'Other' and not remarks:
            raise ValueError('Enter remarks when choosing Other.')
        room_key = payload.get('room')
        if not isinstance(room_key, str) or not room_key:
            raise ValueError('Select a destination classroom.')
        with transaction.atomic():
            lock_bookings()
            now = local_now()
            day = now.date()
            if payload.get('date') != day.isoformat():
                raise ValueError('The class date changed. Reopen Room Transfer.')
            catalog = cu._load_room_catalog()
            schedule, running = running_classes(catalog, now, campus)
            row = next((row for row in running if cu.exact_transfer_key(row) == payload.get('source')), None)
            if not row or row['room_key'] != payload.get('from_room'):
                raise ValueError('This class is no longer running in its original classroom.')
            plan = transfer_plan(payload, catalog, row, schedule, now)
            scope, start, end, sessions, _, window = plan
            details = plan_details(plan, catalog[1])
            if scope != 'class' and payload.get('sessions') != [
                f'{item["date"]}:{item["key"]}' for item in details['sessions']
            ]:
                raise ValueError('The affected sessions changed. Go back and review the transfer duration.')
            destination = plan_destinations(catalog, row, plan, room_key)[0]
            student_counts = [item['student_count'] for item in details['sessions']]
            count = max((value for value in student_counts if value is not None), default=None)
            if None in student_counts:
                entered = payload.get('student_count')
                if type(entered) is not int or not 1 <= entered <= 99999:
                    raise ValueError('Enter the number of students present to check room capacity.')
                count = max(count or 0, entered)
            if destination['capacity'] < count:
                raise ValueError(f'The destination has {destination["capacity"]} seats for {count} students.')
            source = catalog[1][row['room_key']]
            group = None
            actor = request.user.get_full_name() or request.user.get_username()
            if scope != 'class':
                group = ClassroomTransferRequest.objects.create(
                    status='completed', transfer_type='immediate', effective_date=start, end_date=end,
                    faculty_id=row['instructor_id'], faculty_name=row['instructor_name'],
                    subject=f'{row["subject_code"]} – {row["subject_name"]}', campus=source['campus'],
                    destination_key=destination['key'], initiated_by=request.user, confirmed_at=now,
                    data={'scope': scope, 'label': details['label'], 'session_count': len(sessions),
                          'reason': reason, 'remarks': remarks, 'window': details['window']},
                )
            saved_transfers = []
            for index, (session_day, session, begin, finish) in enumerate(sessions):
                reserve = window if index == 0 and window else (None, None)
                transfer = ClassroomTransfer.objects.create(
                    request=group, occurrence_key=cu.exact_transfer_key(session), master_timetable_id=session['id'],
                    class_date=session_day, from_time=begin, to_time=finish,
                    reserved_from=reserve[0], reserved_until=reserve[1],
                    faculty_id=session['instructor_id'], faculty_name=session['instructor_name'],
                    subject_code=session['subject_code'], subject_name=session['subject_name'],
                    original_room_key=session['room_key'], destination_room_key=destination['key'],
                    original_location=location_label(catalog[1][session['room_key']]), destination_location=destination['label'],
                    purpose=reason, remarks=remarks, transferred_by=request.user, transferred_by_role=user_role,
                    transferred_by_label=actor, student_count=session.get('student_count') or (count if len(sessions) == 1 else None),
                )
                saved_transfers.append(transfer)
            if user_role in CLASSROOM_OPERATOR_ROLES:
                from .classroom_email import transfer_email
                from .room_transfer_history import session as transfer_session

                event = f'group:{group.pk}' if group else f'occurrence:{transfer.pk}'
                transfer_email(event, request.user, '. '.join(filter(None, (reason, remarks))),
                               [transfer_session(item) for item in saved_transfers])
        return JsonResponse({'id': transfer.pk, 'message': (
            f'{transfer.subject_code} moved from Room {source["room_code"]} to Room {destination["code"]}.'
            if len(sessions) == 1 else f'{len(sessions)} {transfer.subject_code} sessions moved to Room {destination["code"]}.'
        )})
    except MaintenanceDetailsError as error:
        return JsonResponse({'error': str(error), 'maintenance_errors': error.fields}, status=400)
    except DestinationAvailabilityError as error:
        return JsonResponse({'error': str(error), 'validation_issues': error.issues}, status=400)
    except (ValueError, OverflowError) as error:
        return JsonResponse({'error': str(error)}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'The transfer could not be completed. Check availability and try again.'}, status=409)
