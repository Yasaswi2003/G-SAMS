"""Transfer scheduled timetable occurrences and confirmed classroom bookings."""
import json
from datetime import date, datetime, time, timedelta

from django.db import DatabaseError, transaction
from django.db.models import Q
from django.db.models.functions import Trim, Upper
from django.http import JsonResponse, QueryDict
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from . import class_utilization as cu
from .booking_workflow import audit, lock_bookings, role
from .classroom_transfer import availability, campus_classrooms, faculty_details, local_now, location_label, transfer_access
from .classroom_maintenance import window_map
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


def destination_filters(catalog, source_room):
    buildings = {}
    for room in campus_classrooms(catalog[0], source_room['campus_key']):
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
    if (start < today and not this_week) or end < start or (end - start).days > 92:
        raise ValueError('Choose this week or a range starting today or later, up to 93 days.')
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
    )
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
        if dates[0] < today or (dates[-1] - dates[0]).days > 92:
            raise ValueError('Choose dates starting today or later within 93 days of each other.')
        return dates
    first = parse_period(params.get('start_date'), date.fromisoformat)
    last = parse_period(params.get('end_date'), date.fromisoformat) if flow == 'range' else first
    span = (last - first).days
    if first < today or span < 0 or span > 92 or (flow == 'range' and span < 7):
        raise ValueError('Choose upcoming dates. More Than a Week covers 8 to 93 days.')
    return [first + timedelta(days=day) for day in range(span + 1)]


def source_periods(catalog, room, dates, now):
    return source_periods_for_rooms(catalog, {room['key']: room}, dates, now)


def source_periods_for_rooms(catalog, rooms, dates, now):
    from .room_transfer_history import active_booked_transfers

    rooms = {key: room for key, room in rooms.items() if not room['maintenance']}
    if not rooms:
        return {}
    windows = window_map(dates[0], dates[-1], rooms)
    transferred_bookings = active_booked_transfers(dates[0], dates[-1])
    bookings_by_day = {}
    for booking in ClassroomBooking.objects.filter(
        is_active=True, status='confirmed', booking_date__in=dates,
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


def cohort_identity(row):
    program = row.get('course_code') or row.get('branch_code')
    section = row.get('section')
    batch = row.get('batch')
    return tuple(map(cu._normalise, (program, batch, section))) if program and section and batch else None


def compatible_classroom_types(chosen):
    """Use the timetable's classification, including paired TP subject codes."""
    by_term = {}
    for day, row, _, _, booking in chosen:
        term = booking.semester_flag if booking and booking.semester_flag else cu.get_current_semester(day)
        by_term.setdefault(term, []).append((row, booking))

    class_types = set()
    for term, periods in by_term.items():
        codes = {cu._normalise(row['subject_code']) for row, _ in periods}
        partners = {code: code[:-1] if code.endswith('P') else code + 'P' for code in codes}
        types_by_code, types_by_id = {}, {}
        matches = cu.active_timetable_rows(term).annotate(code_key=Upper(Trim('subject_code'))).filter(
            code_key__in=codes | set(partners.values()),
        ).values_list('id', 'code_key', 'subject_type')
        for row_id, code, value in matches:
            kind = cu._normalise(value)
            types_by_id[row_id] = kind
            types_by_code.setdefault(code, set()).add(kind)
        for row, booking in periods:
            code = cu._normalise(row['subject_code'])
            recorded = types_by_code.get(code, set())
            kind = next(iter(recorded)) if booking and len(recorded) == 1 else (
                types_by_id.get(row['id']) if not booking else None
            )
            if kind == 'TP' and 'TP' in types_by_code.get(partners[code], ()):
                kind = 'P' if code.endswith('P') else 'T'
            if kind not in ('T', 'P'):
                raise ValueError(
                    f'Classroom type could not be verified for {row["subject_code"] or row["subject_name"]}. '
                    'The selected class needs a theory or lab classification in the timetable.'
                )
            class_types.add(kind)
    if len(class_types) > 1:
        raise ValueError('The selected periods include both theory and lab classes. Transfer them separately.')
    return {'lab'} if class_types == {'P'} else {'l1', 'l2', 'general'}


def destination_classroom_type(room):
    if room['category_key'] in {'l1', 'l2', 'lab'}:
        return room['category_key']
    return {'classroom': 'general', 'general': 'general', 'psychology': 'lab'}.get(room['report_category_key'])


def changed_transfer_times(params, keys, chosen):
    change = params.get('change_time')
    if not isinstance(change, dict):
        raise ValueError('Enter a new start and end time.')
    start = parse_period(change.get('start'), time.fromisoformat)
    end = parse_period(change.get('end'), time.fromisoformat)
    if start.tzinfo or end.tzinfo or end <= start:
        raise ValueError('New End Time must be later than New Start Time.')
    _, (first_day, _, first_start, first_end, _) = min(
        zip(keys, chosen), key=lambda item: (item[1][0], item[1][2], item[1][3], item[0]),
    )
    start_offset = datetime.combine(first_day, start) - datetime.combine(first_day, first_start)
    end_offset = datetime.combine(first_day, end) - datetime.combine(first_day, first_end)
    after_hours = params.get('after_hours') is True or any(
        original_end > time(cu.TIME_END_DEFAULT) for _, _, _, original_end, _ in chosen
    )
    earliest = time(cu.TIME_START_DEFAULT)
    latest = time(cu.TIME_END_AFTER_HOURS if after_hours else cu.TIME_END_DEFAULT)
    schedule = {}
    for key, (day, row, original_start, original_end, _) in zip(keys, chosen):
        original_begin = datetime.combine(day, original_start)
        original_finish = datetime.combine(day, original_end)
        new_begin, new_finish = original_begin + start_offset, original_finish + end_offset
        label = f'{row["subject_code"] or row["subject_name"]} on {day:%d %b %Y}, {original_start:%H:%M}–{original_end:%H:%M}'
        if new_finish <= new_begin:
            raise ValueError(f'{label}: New End Time must be later than New Start Time.')
        if new_finish - new_begin > original_finish - original_begin:
            raise ValueError(f'{label}: the new duration cannot exceed the original duration.')
        if (new_begin.date() != day or new_finish.date() != day
                or not earliest <= new_begin.time() < new_finish.time() <= latest):
            raise ValueError(f'{label}: choose a time within {earliest:%H:%M}–{latest:%H:%M}.')
        schedule[key] = {'date': day.isoformat(), 'start': new_begin.time().isoformat(),
                         'end': new_finish.time().isoformat()}
    return schedule


class DestinationAvailabilityError(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__('\n'.join(issues.values()))


def reschedule_plan(params, catalog, keys, chosen, source_room, now, destination_key=None, *,
                    period_rooms=None, review_rooms=None, review_issues=None, classroom_types=None):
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
    if destination_key and classroom_types is not None:
        if destination_classroom_type(catalog[1][destination_key]) not in classroom_types:
            raise ValueError('The selected classroom type is incompatible with the selected class.')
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
    ordered = sorted(assigned.values())
    overlap = ''
    for first, second in zip(ordered, ordered[1:]):
        if period_rooms is None and first[0] == second[0] and first[2] > second[1]:
            overlap = f'{second[0]:%d %b %Y}, {second[1]:%H:%M}: selected periods overlap in the destination classroom.'
            if params.get('keep_schedule') is not True or review_issues is None:
                raise ValueError(overlap)
            break

    suppressed = {(day, row.get('occurrence_key')) for day, row, _, _, booking in chosen if booking is None}
    bookings_moved = [booking.pk for *_, booking in chosen if booking is not None]
    available_by_key, blocked, weeks = None, {}, {}
    faculty_conflicts = set()
    cohort_conflicts = set()
    unverified_faculty = set()
    for key, (_, row, _, _, _) in zip(keys, chosen):
        day, start, end = assigned[key]
        monday = day - timedelta(days=day.weekday())
        week_key = (cu.get_current_semester(day), monday)
        if week_key not in weeks:
            weeks[week_key] = cu._load_timetable(week_key[0], catalog[1], catalog[2], week_start=monday)
        weekday = cu.DAYS[day.weekday()]
        schedule = [item for item in weeks[week_key] if item['weekday'] == weekday
                    and (day, item['occurrence_key']) not in suppressed]
        overlapping = [item for item in schedule if not item.get('room_transfer_hold')
                       and time.fromisoformat(item['exact_start']) < end and time.fromisoformat(item['exact_end']) > start]
        faculty = cu._normalise(row['instructor_id'])
        cohort = cohort_identity(row) if assigned[key] != originals[key] else None
        prefix = f'{day:%a, %d %b %Y}, {start:%H:%M}–{end:%H:%M}'
        if faculty in ('', 'NOT PROVIDED') and (
            params.get('explicit_destination') is True or params.get('keep_schedule') is True or destination_key
        ):
            unverified_faculty.add(f'{prefix}: Faculty ID is missing for {row["instructor_name"] or row["subject_name"]}.')
        for clash in overlapping:
            same_faculty = faculty not in ('', 'NOT PROVIDED') and cu._normalise(clash['instructor_id']) == faculty
            same_cohort = cohort and cohort_identity(clash) == cohort
            if not same_faculty and not same_cohort:
                continue
            detail = (f'{prefix}: faculty or class conflict with {clash["subject_code"]} {clash["subject_name"]} '
                      f'({clash["instructor_name"]}, Room {clash["room_code"]}, {clash["building"]}, '
                      f'{clash["campus"]}, {clash["exact_start"][:5]}–{clash["exact_end"][:5]}).')
            (faculty_conflicts if same_faculty else cohort_conflicts).add(detail)
        if faculty not in ('', 'NOT PROVIDED'):
            bookings = ClassroomBooking.objects.filter(
                Q(teacher_id__iexact=faculty) | (Q(teacher_id='') & (
                    Q(booked_by__emp_id__iexact=faculty) | Q(booked_by__username__iexact=faculty)
                )),
                booking_date=day, from_time__lt=end, to_time__gt=start, is_active=True,
                status__in=('pending', 'hod_approved', 'confirmed'),
            ).exclude(pk__in=bookings_moved).select_related('booked_by')
            for booking in bookings:
                faculty_conflicts.add(
                    f'{prefix}: {booking.teacher_name or row["instructor_name"]} is booked for '
                    f'{booking.subject_code} {booking.subject_name or booking.title} in Room {booking.room_code}, '
                    f'{booking.from_time:%H:%M}–{booking.to_time:%H:%M}.'
                )
        candidates = availability(
            catalog, {'campus': campus}, {'room_key': '', 'occurrence_key': ''}, day, start, end,
            schedules=schedule, room_key=destination_key, restoring=True, excluded_bookings=bookings_moved, explain=True,
        )
        eligible = {}
        for item in candidates:
            room = catalog[1][item['key']]
            classroom_type = destination_classroom_type(room)
            if period_rooms is not None and classroom_types is not None and classroom_type not in classroom_types:
                continue
            capacity = room['capacity'] or 0
            unchanged = item['key'] == row['room_key'] and (day, start, end) == originals[key]
            if review_rooms is not None and capacity:
                review_rooms[item['key']] = {**item, 'capacity': capacity}
            if item['state'] == 'Available' and capacity and not unchanged:
                eligible[item['key']] = {**item, 'capacity': capacity, 'classroom_type': classroom_type}
                continue
            reason = 'Original classroom' if unchanged else item['state']
            if reason == 'Available':
                reason = 'Capacity not recorded'
            if reason == 'Occupied':
                reason = item.get('conflict') or reason
            if reason == 'Under maintenance' and destination_key:
                windows = window_map(day, day, [destination_key])
                details = [f'{window.start:%H:%M}–{window.end:%H:%M}'
                           for window in windows.get((destination_key, day), ())
                           if window.start < end and window.end > start]
                if details:
                    reason += ' · ' + ', '.join(details)
            conflict = blocked.setdefault(item['key'], {'key': item['key'], 'room': item['label'], 'periods': []})
            conflict['periods'].append(f'{prefix}: {reason}')
        if period_rooms is not None:
            period_rooms[key] = eligible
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
                raise ValueError(f'{day:%d %b %Y}, {start:%H:%M}: selected periods overlap for the same {kind}.')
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
    if params.get('action') == 'range_periods':
        return range_periods(params, catalog, room, campus, now)
    flow = params.get('flow')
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
        periods = source_periods_for_rooms(catalog, {key: catalog[1][key] for key in by_room}, dates, now)
        if any(item['key'] not in periods or periods[item['key']][1]['room_key'] != item['room'] for item in entries):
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
    if 'change_time' in params:
        if not keep_schedule:
            raise ValueError('Time changes must use the selected timetable dates.')
        schedule = changed_transfer_times(params, keys, chosen)
        params = params.copy()
        params['schedule'] = schedule
    classroom_types = compatible_classroom_types(chosen) if keep_schedule else None
    changed_schedule = (
        keep_schedule or bool(params.get('schedule')) or (flow == 'timetable' and params.get('action') == 'save')
        or bool(params.get('destination_campus') and params.get('destination_campus') != room['campus_key'])
    )
    action = params.get('action')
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
            params, catalog, keys, chosen, room, now, destination_key, classroom_types=classroom_types,
        )
        capacity = destinations[0]['capacity']
        count = params.get('student_count')
        if any((row.get('student_count') or (count if type(count) is int and count > 0 else capacity + 1)) > capacity
               for _, row, _, _ in sessions):
            raise ValueError('Enter the highest class headcount and choose a classroom with enough seats.')
        return JsonResponse({'room': destinations[0]['label'], 'faculty_available': True, 'room_available': True,
                             'schedule': {key: {'date': day.isoformat(), 'start': start.isoformat(), 'end': end.isoformat()}
                                          for key, (day, start, end) in assigned.items()}})
    if params.get('explicit_destination') is True and not changed_schedule:
        raise ValueError('Choose the destination schedule before proceeding.')
    split = params.get('destinations')
    if split is not None and (flow != 'timetable' or action != 'save' or not isinstance(split, dict)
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
    schedules, cache = {}, {}
    for day in days:
        term = cu.get_current_semester(day)
        key = (term, day - timedelta(days=day.weekday()))
        if key not in cache:
            cache[key] = cu._load_timetable(term, catalog[1], catalog[2], week_start=day)
        schedules[day] = cache[key]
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
        per_period = {} if flow == 'timetable' and len(keys) > 1 and not review else None
        if changed_schedule:
            assigned, destinations, conflicts = reschedule_plan(
                params, catalog, keys, chosen, room, now, period_rooms=per_period, review_rooms=review_rooms,
                review_issues=review_issues, classroom_types=classroom_types,
            )
            if per_period is not None:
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
            key: [item for item in per_period[key].values() if item['capacity'] >= (row.get('student_count') or 0)]
            for key, (_, row, _, _, _) in zip(keys, chosen)
        } if per_period is not None else {}
        if conflicts is not None and known_count:
            conflicts.extend({'room': item['label'], 'periods': [
                f'Capacity {item["capacity"]}. At least {known_count} seats are required.',
            ]} for item in destinations if item['capacity'] < known_count)
        if review_rooms is not None:
            available_keys = {item['key'] for item in destinations}
            destinations = [{**item, 'available': key in available_keys} for key, item in review_rooms.items()]
        available_rooms = [item for item in destinations if item['capacity'] >= known_count]
        locations = [
            {field: item[field] for field in ('building', 'building_label', 'floor', 'capacity')}
            for item in available_rooms
        ] if keep_schedule else []
        if keep_schedule:
            available_rooms = [item for item in available_rooms if item['classroom_type'] in classroom_types]
        return JsonResponse({'periods': [display(key) for key in keys],
                             'campus': params.get('destination_campus') or room['campus_key'], 'campuses': campuses,
                             'today': now.date().isoformat(),
                             'schedule_warning': overlap,
                             'validation_issues': review_issues or {},
                             'conflicts': conflicts or [], 'period_rooms': period_options,
                             'needs_count': needs_count, 'rooms': available_rooms, 'locations': locations})
    if params.get('action') != 'save':
        raise ValueError('Choose a transfer action.')
    reason, remarks = params.get('reason'), params.get('remarks', '')
    if reason not in REASONS or not isinstance(remarks, str) or len(remarks) > 1000:
        raise ValueError('Choose a reason and enter up to 1,000 characters of remarks.')
    if reason == 'Other' and not remarks.strip():
        raise ValueError('Enter remarks when choosing Other.')
    count = params.get('student_count')
    if split is not None:
        if changed_schedule:
            per_period = {}
            assigned, _, conflicts = reschedule_plan(
                params, catalog, keys, chosen, room, now, period_rooms=per_period, classroom_types=classroom_types,
            )
            conflicts_by_room = {item['room']: item['periods'] for item in conflicts}
            for key, destination_key in split.items():
                if destination_key not in per_period[key]:
                    day, start, end = assigned[key]
                    target = catalog[1].get(destination_key)
                    reasons = conflicts_by_room.get(location_label(target), []) if target else []
                    raise ValueError(f'{day:%d %b %Y}, {start:%H:%M}–{end:%H:%M}: destination unavailable. '
                                     + '\n'.join(reasons))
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
                params, catalog, keys, chosen, room, now, destination_key, classroom_types=classroom_types,
            )
            destination = destinations[0]
        else:
            assigned = {key: (day, start, end) for key, (day, _, start, end, _) in zip(keys, chosen)}
            destination = plan_destinations(catalog, source, plan, destination_key)[0]
        destinations_by_period = dict.fromkeys(keys, destination)
    for key, (day, row, start, _, _) in zip(keys, chosen):
        capacity = destinations_by_period[key]['capacity']
        required = row.get('student_count')
        if required is None and (type(count) is not int or not 1 <= count <= capacity):
            raise ValueError(f'{day:%d %b %Y}, {start:%H:%M}: enter the highest class headcount within the destination capacity.')
        if required is not None and required > capacity:
            raise ValueError(f'{day:%d %b %Y}, {start:%H:%M}: choose a classroom with enough seats for every selected period.')
    destination_keys = {item['key'] for item in destinations_by_period.values()}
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
    subjects = {(row['subject_code'] or row['subject_name']) for _, row, _, _ in sessions}
    destination_label = destination['label'] if len(destination_keys) == 1 else f'{len(destination_keys)} classrooms'
    return JsonResponse({'message': f'{len(chosen)} selected periods moved to {destination_label}.',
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
        campus = campus_code(request.user.campus) if user_role == 'DOI' else None
        if campus == '':
            return JsonResponse({'error': 'Your DOI account needs an assigned campus to transfer classes.'}, status=403)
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
                                 'room_filters': destination_filters(catalog, catalog[1][row['room_key']]) if row else []})

        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError('Invalid transfer details.')
        reason, remarks = payload.get('reason'), payload.get('remarks', '')
        if reason not in REASONS:
            raise ValueError('Select a transfer reason.')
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
        return JsonResponse({'id': transfer.pk, 'message': (
            f'{transfer.subject_code} moved from Room {source["room_code"]} to Room {destination["code"]}.'
            if len(sessions) == 1 else f'{len(sessions)} {transfer.subject_code} sessions moved to Room {destination["code"]}.'
        )})
    except DestinationAvailabilityError as error:
        return JsonResponse({'error': str(error), 'validation_issues': error.issues}, status=400)
    except (ValueError, OverflowError) as error:
        return JsonResponse({'error': str(error)}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'The transfer could not be completed. Check availability and try again.'}, status=409)
