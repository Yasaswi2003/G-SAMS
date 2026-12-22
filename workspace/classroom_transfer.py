"""Date-specific room changes for recurring master timetable entries."""
import json
from collections import Counter
from datetime import date, datetime, time, timedelta
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import DatabaseError, connections, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.db.models.functions import Trim, TruncMonth, Upper
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_http_methods

from usermanagement.models import EmployeeMaster, ResearchFaculty, User

from . import class_utilization as cu
from .booking_workflow import CLASSROOM_OPERATOR_ROLES, lock_bookings, role
from .classroom_maintenance import local_now, window_map
from .holidays import closures_on
from .models import ClassroomBooking, ClassroomTransfer, ClassroomTransferRequest, TimeTableMaster


TOKEN_SALT = 'classroom-transfer-occurrence'


def transfer_access(view):
    @login_required
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if role(request.user) not in (*CLASSROOM_OPERATOR_ROLES, 'CAMPUS_ADMIN'):
            return HttpResponseForbidden('Room transfers require HOSPITALITY or Admin access.')
        return view(request, *args, **kwargs)
    return guarded


def user_scope_room(user, room):
    from .booking_workflow import campus_key, role
    active_role = role(user)
    if active_role != 'HOSPITALITY' and (not user.campus or campus_key(room.get('campus')) != campus_key(user.campus)):
        return False
    if active_role in ('ADMIN', 'CAMPUS_ADMIN'):
        return True
    if active_role == 'HOSPITALITY':
        return True
    return False


def faculty_details(empid):
    if not isinstance(empid, str) or not empid.strip() or len(empid.strip()) > 25:
        raise ValueError('Enter a valid employee ID.')
    key = cu._normalise(empid)
    try:
        master = EmployeeMaster.objects.using(cu.GITAM_DATABASE).alias(
            employee_key=Upper(Trim('empid')),
        ).filter(employee_key=key).values(
            'empid', 'emp_name', 'emailid', 'mobile', 'phone1', 'phone2', 'campus',
            'dept_name', 'dept_code', 'designation', 'emp_status',
        ).first()
    except DatabaseError:
        # The standalone timetable database can omit the employee directory.
        tables = connections[cu.GITAM_DATABASE].introspection.table_names()
        if any(table.casefold() == EmployeeMaster._meta.db_table.casefold() for table in tables):
            raise
        master = None
    master = master or {}
    account = User.objects.alias(
        employee_key=Upper(Trim('emp_id')), username_key=Upper(Trim('username')),
    ).filter(Q(employee_key=key) | Q(username_key=key)).first()
    research = ResearchFaculty.objects.filter(is_active=True).alias(
        employee_key=Upper(Trim('emp_id')),
    ).filter(employee_key=key).first()
    assigned = TimeTableMaster.objects.using(cu.GITAM_DATABASE).alias(
        employee_key=Upper(Trim('empid')),
    ).filter(employee_key=key)
    entry = assigned.values('empid', 'empname').order_by('-id').first()
    if not (master or account or research or entry):
        raise ValueError('No faculty record found.')
    status = cu._normalise(master.get('emp_status'))
    if (status and status != 'A') or (not status and account and not account.is_active):
        raise ValueError('This employee is inactive.')
    entry = entry or {}
    campus = cu._normalise(master.get('campus') or (account and account.campus))
    if not campus:
        campuses = {cu._normalise(value) for value in assigned.order_by().values_list('campus_code', flat=True).distinct()
                    if value and value.strip()}
        if len(campuses) == 1:
            campus = campuses.pop()
    phone = next((value for value in (
        master.get('mobile'), master.get('phone1'), master.get('phone2'),
        account and account.phone, research and research.phone,
    ) if value and str(value).strip()), '')
    return {
        'id': str(master.get('empid') or entry.get('empid') or key).strip(),
        'name': str(master.get('emp_name') or (account and account.get_full_name())
                    or (research and research.name) or entry.get('empname') or '').strip(),
        'email': str(master.get('emailid') or (account and account.email) or (research and research.email) or '').strip(),
        'phone': str(phone).strip(), 'campus': campus,
        'department_code': master.get('dept_code') or (account and account.dept_code) or '',
        'department': master.get('dept_name') or (account and account.dept_code) or (research and research.department) or '',
        'designation': master.get('designation') or (account and account.designation_code) or (research and research.designation) or '',
        'status': 'Active' if status or account or research else 'Unavailable',
    }


def location_label(room):
    return ' · '.join((room['campus'], room['building'], 'Floor ' + (room['floor_code'] or 'unrecorded'),
                       'Room ' + room['room_code']))


def occurrence_token(row, day, faculty, user):
    return signing.dumps({
        'key': row['occurrence_key'], 'date': day.isoformat(), 'faculty': faculty['id'], 'user': user.pk,
        'subject': [row['subject_code'], row['subject_name']],
    }, salt=TOKEN_SALT)


def read_occurrence(token, user, catalog, *, saved=False, trusted=False):
    if not isinstance(token, str):
        raise ValueError('Select a scheduled class.')
    try:
        payload = signing.loads(token, salt=TOKEN_SALT, max_age=None if saved else 3600)
    except signing.BadSignature as error:
        raise ValueError('This timetable selection has expired. Reload the week and select the class again.') from error
    if payload['user'] != user.pk and not trusted:
        raise ValueError('Select a scheduled class from your timetable view.')

    day = date.fromisoformat(payload['date'])
    faculty = faculty_details(payload['faculty'])
    _, by_key, aliases = catalog
    starts = cu._load_timetable(cu.get_current_semester(day), by_key, aliases, faculty_id=faculty['id'])
    row = next((item for item in starts if item['occurrence_key'] == payload['key']
                and [item['subject_code'], item['subject_name']] == payload['subject']
                and item['weekday'] == cu.DAYS[day.weekday()]), None)
    if row is None or not row['room_key']:
        raise ValueError('The original class or classroom is no longer scheduled.')
    if not user_scope_room(user, by_key[row['room_key']]):
        raise ValueError('This class is outside your authorized campus or department.')
    start, end = time.fromisoformat(row['exact_start']), time.fromisoformat(row['exact_end'])
    if not saved and datetime.combine(day, start) <= local_now().replace(tzinfo=None):
        raise ValueError('Past or in-progress classes cannot be transferred.')
    if not transfer_hours(start, end):
        raise ValueError('Choose a class scheduled entirely between 08:00 AM and 04:00 PM.')
    if not saved and ClassroomTransfer.objects.active().filter(
        class_date=day, occurrence_key__in=(row['occurrence_key'], cu.exact_transfer_key(row)),
    ).exists():
        raise ValueError('This class occurrence has already been transferred.')
    if closures_on(day, row['campus']):
        raise ValueError('This class falls on a campus closure.')
    return faculty, row, day, start, end


def transfer_hours(start, end):
    return time(cu.TIME_START_DEFAULT) <= start < end <= time(cu.TIME_END_DEFAULT)


def campus_classrooms(rooms, campus):
    classroom_categories = cu.TOTAL_CLASSROOM_CATEGORIES | {'psychology'}
    return [room for room in rooms if room['campus_key'] == campus
            and room['report_category_key'] in classroom_categories]


def availability_bookings(dates, start, end, excluded=()):
    return ClassroomBooking.objects.filter(
        is_active=True, status__in=('pending', 'hod_approved', 'confirmed'),
        booking_date__in=dates, from_time__lt=end, to_time__gt=start,
    ).exclude(status='pending', booking_source='hod_request').exclude(pk__in=excluded).values(
        'booking_date', 'room_key', 'campus_code', 'building_name', 'room_code', 'title', 'subject_code',
        'subject_name', 'teacher_name', 'teacher_id', 'booked_by__username', 'booked_by__emp_id', 'from_time', 'to_time',
    )


def availability(catalog, faculty, row, day, start, end, *, schedules=None, room_key=None, restoring=False,
                 all_campuses=False, excluded_bookings=(), explain=False, original_room=False, building=None,
                 candidate_rooms=None, bookings=None, windows=None):
    rooms, by_key, aliases = catalog
    if not faculty['campus'] and not all_campuses:
        raise ValueError('The faculty member’s campus could not be determined from existing records.')
    campus_rooms = candidate_rooms if candidate_rooms is not None else (
        [room for room in rooms if room['report_category_key'] in cu.TOTAL_CLASSROOM_CATEGORIES | {'psychology'}]
        if all_campuses else campus_classrooms(rooms, faculty['campus'])
    )
    if original_room:
        room = by_key.get(room_key)
        campus_rooms = [room] if room and room['campus_key'] == faculty['campus'] else []
    elif not campus_rooms and candidate_rooms is None:
        raise ValueError('No active classrooms are recorded for the faculty member’s campus.')
    if room_key is not None:
        campus_rooms = [room for room in campus_rooms if room['key'] == room_key]
        if not campus_rooms:
            return []
    if building:
        campus_rooms = [room for room in campus_rooms if room['building_key'] == building]
        if not campus_rooms:
            return []
    weekday = cu.DAYS[day.weekday()]
    if schedules is None:
        schedules = cu._load_timetable(cu.get_current_semester(day), by_key, aliases, week_start=day)
    occupied = {}
    for item in schedules:
        if restoring and item['occurrence_key'] == row['occurrence_key']:
            continue
        begins, ends = time.fromisoformat(item['exact_start']), time.fromisoformat(item['exact_end'])
        if item['weekday'] == weekday and begins < end and ends > start:
            keys = (item['room_key'],) if item['room_key'] else aliases.get(
                (item['campus_key'], cu._normalise(item['room_code'])), ())
            detail = ''
            if explain:
                label = ' · '.join(filter(None, (item.get('subject_code'), item.get('subject_name'),
                    item.get('instructor_name'), item.get('course_code') or item.get('branch_code'),
                    item.get('batch'), item.get('section'))))
                detail = f'{begins:%H:%M}–{ends:%H:%M} {label}'
            for key in keys:
                occupied.setdefault(key, []).append(detail)
    if bookings is None:
        bookings = availability_bookings((day,), start, end, excluded_bookings)
    for booking in bookings:
        room = by_key.get(booking['room_key']) or cu._resolve_room(
            {**booking, 'room_number': booking['room_code']}, by_key, aliases,
        )
        keys = (room['key'],) if room else aliases.get(
            (cu._normalise(booking['campus_code']), cu._normalise(booking['room_code'])), ())
        detail = ''
        if explain:
            label = ' · '.join(filter(None, (booking['subject_code'], booking['subject_name'] or booking['title'],
                                               booking['teacher_name'] or booking['booked_by__username'])))
            detail = f"{booking['from_time']:%H:%M}–{booking['to_time']:%H:%M} {label}"
        for key in keys:
            occupied.setdefault(key, []).append(detail)
    if windows is None:
        windows = window_map(day, day, [room['key'] for room in campus_rooms])
    closed_campuses = {campus for campus in {room['campus'] for room in campus_rooms} if closures_on(day, campus)}
    source = by_key.get(row['room_key'], {})
    destinations = []
    for room in campus_rooms:
        key = room['key']
        if key == row['room_key'] and not restoring:
            state = 'Original classroom'
        elif room['maintenance'] or any(window.start < end and window.end > start
                                        for window in windows.get((key, day), ())):
            state = 'Under maintenance'
        elif room['campus'] in closed_campuses:
            state = 'Campus closed'
        elif key in occupied:
            state = 'Occupied'
        elif all_campuses and source.get('category_key') and room['category_key'] != source['category_key']:
            state = 'Room type mismatch'
        else:
            state = 'Available'
        destinations.append({
            'key': key, 'building': room['building_key'], 'campus': room['campus'],
            'building_label': cu._building_label(room['building_code'], room['building']),
            'floor': room['floor_code'] or 'Unrecorded',
            'label': location_label(room), 'code': room['room_code'], 'state': state,
            **({'conflict': 'Occupied by ' + '; '.join(occupied[key])}
               if explain and state == 'Occupied' else {}),
        })
    return destinations


@transfer_access
@require_GET
def classroom_transfer(request, manage=False):
    from .classroom_transfer_requests import REASONS, reconcile_expired
    now = local_now()
    today = now.date()
    reconcile_expired(today)
    records = ClassroomTransferRequest.objects.all()
    legacy = ClassroomTransfer.objects.active().filter(request__isnull=True)
    campus = str(request.user.campus or '').strip()
    if campus:
        records = records.filter(campus__iexact=campus)
        legacy = legacy.filter(Q(original_room_key__istartswith=campus + '|') | Q(destination_room_key__istartswith=campus + '|'))
    counts = dict(records.order_by().values_list('status').annotate(total=Count('pk')))
    outdated = Q(status='completed', transfer_type='temporary', end_date__lt=today)
    awaiting_expiry = records.filter(outdated).count()
    expired = counts.get('expired', 0) + awaiting_expiry
    completed = counts.get('completed', 0) - awaiting_expiry + legacy.count()
    occurrences = ClassroomTransfer.objects.active().filter(request_id=OuterRef('pk'))
    future = Q(class_date__gt=today) | Q(class_date=today, to_time__gt=now.time())
    editable = Q(class_date__gt=today) | Q(class_date=today, from_time__gt=now.time())
    begun = Q(class_date__lt=today) | Q(class_date=today, from_time__lte=now.time())
    records = records.annotate(has_future=Exists(occurrences.filter(future)), can_reschedule=Exists(occurrences.filter(editable)),
                               has_begun=Exists(occurrences.filter(begun)))
    confirmed = Q(status='completed')
    lifecycle = {
        'scheduled': confirmed & Q(has_future=True, has_begun=False),
        'active': confirmed & Q(has_future=True, has_begun=True),
        'completed': (confirmed & Q(has_future=False)) | Q(status='expired'),
        'cancelled': Q(status='cancelled', confirmed_at__isnull=False),
    }
    totals = {name: records.filter(query).count() for name, query in lifecycle.items()}
    if manage:
        records = records.filter(Q(confirmed_at__isnull=False) | confirmed | Q(status='expired'))
    filters = {name: request.GET.get(name, '').strip() for name in
               ('q', 'campus', 'building', 'department', 'type', 'date', 'status', 'faculty', 'subject', 'start', 'end')}
    if filters['q']:
        query = filters['q']
        search = Q(faculty_id__icontains=query) | Q(faculty_name__icontains=query) | Q(subject__icontains=query)
        reference = cu._normalise(query).removeprefix('RT-')
        if reference.isascii() and reference.isdigit() and len(reference) < 18:
            search |= Q(pk=int(reference))
        records = records.filter(search)
    for name, field in (('campus', 'campus'), ('building', 'destination_key'), ('department', 'department'),
                        ('type', 'transfer_type'), ('subject', 'subject')):
        if filters[name]:
            records = records.filter(**{field + '__icontains': filters[name]})
    if filters['faculty']:
        records = records.filter(Q(faculty_id__icontains=filters['faculty']) | Q(faculty_name__icontains=filters['faculty']))
    if filters['date'] or filters['start'] or filters['end']:
        try:
            start = filters['start'] or filters['date']
            end = filters['end'] or filters['date']
            if start:
                records = records.filter(end_date__gte=date.fromisoformat(start))
            if end:
                records = records.filter(effective_date__lte=date.fromisoformat(end))
        except ValueError:
            records = records.none()
    if manage and filters['status'] in lifecycle:
        records = records.filter(lifecycle[filters['status']])
    elif filters['status'] == 'expired':
        records = records.filter(Q(status='expired') | outdated)
    elif filters['status']:
        records = records.filter(status=filters['status'])
        if filters['status'] == 'completed':
            records = records.exclude(outdated)
    page = Paginator(records.select_related('initiated_by'), 15).get_page(request.GET.get('page'))
    for entry in page:
        entry.display_status = (
            'Cancelled' if entry.status == 'cancelled' else
            ('Active' if entry.has_begun else 'Scheduled') if entry.status == 'completed' and entry.has_future else
            'Completed' if entry.status in ('completed', 'expired') else entry.status.title()
        )
        entry.can_change = (entry.status == 'completed' and entry.transfer_type != 'immediate'
                            and entry.can_reschedule and entry.confirmed_at)
    remaining = request.GET.copy()
    remaining.pop('page', None)
    drafts = list(ClassroomTransferRequest.objects.filter(
        initiated_by=request.user, status__in=('draft', 'pending', 'failed'), campus__iexact=request.user.campus or '',
    ))
    for draft in drafts:
        draft.display_subject = draft.subject
        if draft.subject.startswith('['):
            try:
                code, name = json.loads(draft.subject)
                draft.display_subject = f'{name} | {code}'
            except (ValueError, TypeError):
                pass
    context = {
        'history': Paginator(legacy, 15).get_page(request.GET.get('legacy_page')),
        'records': page, 'drafts': drafts, 'today': today, 'reasons': REASONS,
        'restoration_alerts': records.filter(status='expired', data__has_key='restoration_alerts'),
        'statuses': tuple(lifecycle) if manage else ('draft', 'pending', 'completed', 'cancelled', 'failed', 'expired'),
        'manage': manage, 'transfer_totals': totals, 'managed_total': sum(totals.values()) + legacy.count(),
        'filters': filters, 'page_query': remaining.urlencode(),
        'summary': {'total': sum(counts.values()) + legacy.count(), 'pending': counts.get('pending', 0),
                    'completed': completed, 'cancelled': counts.get('cancelled', 0), 'expired': expired,
                    'draft': counts.get('draft', 0), 'failed': counts.get('failed', 0)},
        'analytics': transfer_analytics(legacy),
    }
    return render(request, 'workspace/classroom_transfer_dashboard.html', context)


def transfer_analytics(legacy):
    confirmed = ClassroomTransferRequest.objects.filter(status__in=('completed', 'expired'))
    types = Counter()
    campuses = Counter()
    buildings = Counter()
    reasons = Counter()
    months = Counter()
    for kind, campus, room, reason, month in confirmed.order_by().annotate(
        month=TruncMonth('confirmed_at'),
    ).values_list('transfer_type', 'campus', 'destination_key', 'data__reason', 'month'):
        types[kind] += 1
        campuses[campus or 'Unrecorded'] += 1
        buildings[' · '.join(room.split('|')[:2]) or 'Unrecorded'] += 1
        reasons[reason or 'Unrecorded'] += 1
        if month:
            months[month.date()] += 1
    for room, month in legacy.order_by().annotate(
        month=TruncMonth('transferred_at'),
    ).values_list('destination_room_key', 'month'):
        campuses[room.partition('|')[0] or 'Unrecorded'] += 1
        buildings[' · '.join(room.split('|')[:2]) or 'Unrecorded'] += 1
        # Map earlier free-text reasons to a single group in the chart.
        reasons['Earlier transfers'] += 1
        if month:
            months[month.date()] += 1
    monthly = []
    if months:
        latest = max(months)
        index = latest.year * 12 + latest.month - 1
        for offset in range(11, -1, -1):
            year, month = divmod(index - offset, 12)
            month_start = date(year, month + 1, 1)
            monthly.append((month_start.strftime('%b %Y'), months[month_start]))

    def chart(title, rows):
        maximum = max((count for _, count in rows), default=1)
        return title, [(label, count, maximum) for label, count in rows]

    return {'temporary': types['temporary'], 'permanent': types['permanent'],
            'charts': [chart('Transfers by campus', campuses.most_common()),
                       chart('Transfers by building', buildings.most_common()),
                       chart('Transfers by reason', reasons.most_common()),
                       chart('Monthly transfer trends', monthly)]}


@transfer_access
@require_GET
def transfer_faculty_search(request):
    query = cu._normalise(request.GET.get('q'))
    if not 2 <= len(query) <= 100:
        return JsonResponse({'results': []})
    try:
        matches = TimeTableMaster.objects.using(cu.GITAM_DATABASE).annotate(
            employee_key=Upper(Trim('empid')),
        ).exclude(employee_key='').exclude(employee_key__isnull=True).filter(
            Q(employee_key__startswith=query) | Q(empname__icontains=query),
        ).values('employee_key').annotate(name=Max('empname')).order_by('employee_key')[:12]
        return JsonResponse({'results': [
            {'id': row['employee_key'], 'name': (row['name'] or '').strip()} for row in matches
        ]})
    except DatabaseError:
        return JsonResponse({'error': 'Faculty suggestions could not be loaded.'}, status=503)


@transfer_access
@require_GET
def transfer_timetable(request):
    try:
        faculty = faculty_details(request.GET.get('empid'))
        reference = date.fromisoformat(request.GET['week']) if 'week' in request.GET else local_now().date()
        monday = reference - timedelta(days=reference.weekday())
        friday = monday + timedelta(days=4)
        days = [monday + timedelta(days=index) for index in range(5)]
        terms = {cu.get_current_semester(day) for day in days}
        catalog = cu._load_room_catalog()
        _, by_key, aliases = catalog
        edit = request.GET.get('edit', '')
        transfers = None
        if edit and edit.isascii() and edit.isdigit() and len(edit) < 18:
            if not ClassroomTransferRequest.objects.filter(pk=int(edit), status='completed', confirmed_at__isnull=False).exists():
                raise ValueError('Select a confirmed transfer to modify.')
            transfers = list(ClassroomTransfer.objects.active().during(monday, friday)
                             .filter(faculty_id__iexact=faculty['id']).exclude(request_id=int(edit)))
        schedules = []
        for term in sorted(terms):
            rows = cu._load_timetable(term, by_key, aliases, week_start=monday if transfers is None else None,
                                      faculty_id=faculty['id'])
            if transfers is not None:
                rows = cu.apply_room_transfers(rows, transfers, by_key, week_start=monday)
            schedules.extend(row for row in rows if row['weekday'] in cu.DEFAULT_DAYS
                and cu.get_current_semester(days[cu.DAYS.index(row['weekday'])]) == term)
        subjects = sorted({(row['subject_code'], row['subject_name']) for row in schedules
                           if row['subject_code'] != 'N/A'}, key=lambda pair: (pair[1].casefold(), pair[0]))
        options = [{'value': json.dumps(pair), 'label': f'{pair[1]} | {pair[0]}'} for pair in subjects]
        subject = request.GET.get('subject', '')
        pair = next((pair for pair in subjects if json.dumps(pair) == subject), None)
        rows = [row for row in schedules if (row['subject_code'], row['subject_name']) == pair]
        subject_details = {field: ', '.join(sorted({str(row[field]) for row in rows if row[field]}))
                           for field in ('section', 'semester', 'batch', 'branch_code')}
        workflow = request.GET.get('workflow') == '1'
        grid = make_grid(rows, days, faculty, request.user, catalog, workflow=workflow)
        today = local_now().date().isoformat()
        headers = cu._day_headers(cu.DEFAULT_DAYS, monday)
        for header in headers:
            header['is_today'] = header['iso_date'] == today
        return JsonResponse({
            'faculty': faculty, 'subjects': options, 'subject': subject if pair is not None else '',
            'subject_details': {**subject_details, 'academic_year': cu.get_current_semester(reference).split('#')[0]},
            'week': monday.isoformat(), 'previous': (monday - timedelta(days=7)).isoformat(),
            'next': (monday + timedelta(days=7)).isoformat(),
            'range': f'{monday:%d %b %Y} – {friday:%d %b %Y}',
            'has_available_slots': any(cell['events'] for hour in grid for cell in hour['cells']),
            'slots': [entry for hour in grid for cell in hour['cells'] for entry in cell['events']],
            'timetable': render(request, 'workspace/weekly_timetable_grid.html', {
                'transfer_mode': True, 'day_headers': headers,
                'transfer_workflow': workflow,
                'grid_rows': grid,
            }).content.decode() if rows else '',
        })
    except (ValueError, OverflowError) as error:
        return JsonResponse({'error': str(error)}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'The faculty timetable could not be loaded.'}, status=503)


def make_grid(schedules, days, faculty, user, catalog, *, workflow=False):
    now = local_now().replace(tzinfo=None)
    rooms, by_key, aliases = catalog
    candidates = [room for room in campus_classrooms(rooms, faculty['campus']) if user_scope_room(user, room)]
    events = {}
    seen = set()
    schedules_by_term = {}
    for row in schedules:
        if row['occurrence_key'] in seen:
            continue
        seen.add(row['occurrence_key'])
        day = days[cu.DAYS.index(row['weekday'])]
        start, end = time.fromisoformat(row['exact_start']), time.fromisoformat(row['exact_end'])
        if ((not workflow and not candidates) or not row['room_key'] or row.get('transferred') or not transfer_hours(start, end)
                or datetime.combine(day, start) <= now or closures_on(day, row['campus'])):
            continue
        term = cu.get_current_semester(day)
        if not workflow:
            if term not in schedules_by_term:
                schedules_by_term[term] = cu._load_timetable(term, by_key, aliases, week_start=day)
            destinations = availability(catalog, faculty, row, day, start, end, schedules=schedules_by_term[term])
            if not any(room['state'] == 'Available' for room in destinations):
                continue
        if row['room_key'] in by_key:
            events.setdefault((day, start.hour), []).append({
                'transfer_token': occurrence_token(row, day, faculty, user),
                'date': day.isoformat(),
                'timing': f'{start:%I:%M %p} to {end:%I:%M %p}',
                'exact': f'{start:%H:%M}-{end:%H:%M}',
                'subject_name': row['subject_name'],
                'subject_code': row['subject_code'],
                'original': location_label(by_key[row['room_key']]),
                'source': {key: by_key[row['room_key']][key] for key in
                           ('key', 'campus', 'building', 'floor_code', 'room_code', 'room_type_label')},
                'section': row['section'], 'semester': row['semester'], 'batch': row['batch'],
                'branch': row['branch_code'] or row['course_code'], 'term': term,
            })
    return [{
        'start_time': time(hour).strftime('%I:%M %p'), 'end_time': time(hour + 1).strftime('%I:%M %p'),
        'display_start': f'{hour:02}:00', 'display_end': f'{hour + 1:02}:00',
        'cells': [{'day': cu.DAYS[index], 'booking_date': day.isoformat(),
                   'events': events.get((day, hour), [])} for index, day in enumerate(days)],
    } for hour in range(cu.TIME_START_DEFAULT, cu.TIME_END_DEFAULT)]


@transfer_access
@require_http_methods(['GET', 'POST'])
def transfer_occurrence(request):
    try:
        if request.method == 'GET':
            catalog = cu._load_room_catalog()
            faculty, row, day, start, end = read_occurrence(request.GET.get('class'), request.user, catalog)
            return JsonResponse({
                'faculty': faculty, 'subject': f"{row['subject_name']} ({row['subject_code']})",
                'timing': f'{day:%A, %d %b %Y} | {start:%I:%M %p} – {end:%I:%M %p}',
                'original': location_label(catalog[1][row['room_key']]),
                'rooms': availability(catalog, faculty, row, day, start, end, room_key=request.GET.get('room')),
            })

        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError('Invalid transfer details.')
        purpose = payload.get('purpose')
        if not isinstance(purpose, str) or not purpose.strip() or len(purpose.strip()) > 1000:
            raise ValueError('Enter a transfer reason of up to 1,000 characters.')
        with transaction.atomic():
            lock_bookings()
            catalog = cu._load_room_catalog()
            faculty, row, day, start, end = read_occurrence(payload.get('class'), request.user, catalog)
            room_key = payload.get('room')
            if not isinstance(room_key, str) or not room_key:
                raise ValueError('Select an available classroom.')
            destination = next(iter(availability(catalog, faculty, row, day, start, end, room_key=room_key)), None)
            if destination is None or destination['state'] != 'Available':
                raise ValueError('The selected classroom is no longer available for the full class timing.')
            transfer = ClassroomTransfer.objects.create(
                occurrence_key=row['occurrence_key'], master_timetable_id=row['id'], class_date=day,
                from_time=start, to_time=end, faculty_id=faculty['id'],
                faculty_name=faculty['name'] or row['instructor_name'], subject_code=row['subject_code'],
                subject_name=row['subject_name'], original_room_key=row['room_key'],
                destination_room_key=destination['key'], original_location=location_label(catalog[1][row['room_key']]),
                destination_location=destination['label'], purpose=purpose.strip(), transferred_by=request.user,
                transferred_by_label=request.user.get_full_name() or request.user.get_username(),
            )
        return JsonResponse({'original': transfer.original_location, 'destination': transfer.destination_location})
    except (ValueError, OverflowError) as error:
        return JsonResponse({'error': str(error)}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'The transfer could not be completed. Reload the timetable and try again.'},
                            status=503)
