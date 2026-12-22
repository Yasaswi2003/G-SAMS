from datetime import date, time, timedelta
from datetime import datetime
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import Http404, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import class_utilization as cu
from .booking_workflow import CLASSROOM_OPERATOR_ROLES, audit, lock_bookings, role
from .classroom_email import operational_email
from .classroom_transfer import availability, faculty_details, local_now, location_label, transfer_access
from .classroom_transfer_requests import audit as transfer_audit
from .models import ClassroomBooking, ClassroomTransfer, ClassroomTransferRequest
from .running_transfer import campus_code


def session(item):
    actor = item.withdrawn_by
    return {
        'date': item.class_date.isoformat(), 'start': item.from_time.isoformat(), 'end': item.to_time.isoformat(),
        'new_date': (item.destination_date or item.class_date).isoformat(),
        'new_start': (item.destination_start or item.from_time).isoformat(),
        'new_end': (item.destination_end or item.to_time).isoformat(),
        'subject_code': item.subject_code, 'subject': item.subject_name, 'faculty': item.faculty_name,
        'faculty_id': item.faculty_id,
        'from_room': item.original_room_key, 'to_room': item.destination_room_key,
        'original': item.original_location, 'destination': item.destination_location,
        'transfer_id': item.pk, 'withdrawn': bool(item.withdrawn_at),
        'withdrawn_at': item.withdrawn_at,
        'withdrawn_by': (actor.get_full_name() or actor.get_username()) if actor else '',
    }


def allowed(user, campus):
    return role(user) in ('ADMIN', 'CAMPUS_ADMIN') and campus_code(user.campus or '') == campus_code(campus) or (
        role(user) == 'HOSPITALITY' and bool(user.campus) and campus_code(user.campus) == campus_code(campus)
    ) or role(user) in ('HOI', 'HOD') and bool(user.campus) and campus_code(user.campus) == campus_code(campus)


def upcoming(item, now):
    return (date.fromisoformat(item.get('new_date', item['date'])),
            time.fromisoformat(item.get('new_end', item['end']))) > (now.date(), now.time())


def active_booked_transfers(first, last, *, original_dates=False):
    result = {}
    groups = ClassroomTransferRequest.objects.filter(
        transfer_type='immediate', status='completed', effective_date__lte=last, end_date__gte=first,
        data__has_key='booking_sessions',
    ).order_by('confirmed_at', 'pk').values('pk', 'data')
    for group in groups:
        for item in group['data']['booking_sessions']:
            day = item['date'] if original_dates else item.get('new_date', item['date'])
            if not item.get('withdrawn') and first.isoformat() <= day <= last.isoformat():
                result[item['booking_id']] = (group['pk'], item)
    return result


def selected_transfer(request, kind, pk):
    transfer = None
    if kind == 'occurrence':
        transfer = get_object_or_404(ClassroomTransfer.objects.select_related('transferred_by', 'request'), pk=pk)
        group = transfer.request
        period = session(transfer)
    elif kind == 'booking':
        group = get_object_or_404(ClassroomTransferRequest.objects.select_related('initiated_by'), pk=pk)
        period = next((item for item in group.data.get('booking_sessions', [])
                       if str(item['booking_id']) == request.GET.get('booking')), None)
        if not period:
            raise Http404
    else:
        raise Http404
    campuses = {campus_code(key.split('|')[0]) for key in (period['from_room'], period['to_room'])}
    if role(request.user) not in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOI'):
        raise Http404
    if role(request.user) in ('HOSPITALITY', 'HOI', 'HOD', 'CAMPUS_ADMIN', 'ADMIN') and (
        not request.user.campus or campus_code(request.user.campus) not in campuses
    ):
        raise Http404
    if role(request.user) == 'HOD' and not department_periods(request.user, [period]):
        raise Http404
    return transfer, group, period


@login_required
@require_GET
def transfer_details(request, kind, pk):
    transfer, group, period = selected_transfer(request, kind, pk)
    catalog = cu._load_room_catalog()
    class_label = ''
    student_count = None
    if transfer:
        actor, actor_name, actor_role = transfer.transferred_by, transfer.transferred_by_label, transfer.transferred_by_role
        performed, reason, remarks = transfer.transferred_at, transfer.purpose, transfer.remarks
        history_id = f'transfer-group-{transfer.request_id}' if transfer.request_id else f'transfer-single-{pk}'
        withdraw_url = reverse('withdraw_room_transfer', args=('occurrence', pk))
    else:
        actor, actor_name = group.initiated_by, group.data.get('transferred_by')
        actor_role = group.data.get('transferred_by_role')
        performed, reason, remarks = group.confirmed_at, group.data.get('reason'), group.data.get('remarks')
        history_id = f'transfer-group-{pk}'
        withdraw_url = reverse('withdraw_booked_room_transfer', args=(pk, period['booking_id']))
    original = catalog[1].get(period['from_room'])
    destination = catalog[1].get(period['to_room'])
    timetable_url = ''
    if destination and not period.get('withdrawn'):
        timetable_url = reverse('room_transfer_destination_timetable', args=(kind, pk))
        if kind == 'booking':
            timetable_url += '?' + urlencode({'booking': period['booking_id']})
    faculty_id = period.get('faculty_id', '')
    student_count = period.get('student_count')
    day = date.fromisoformat(period['date'])
    if kind == 'occurrence':
        faculty_id = transfer.faculty_id
        student_count = transfer.student_count
        if original:
            master = cu._load_timetable(cu.get_current_semester(day), catalog[1], catalog[2], room_key=original['key'])
            selected = transfer.schedule_snapshot or next((row for row in master if row['id'] == transfer.master_timetable_id), None)
            if selected:
                sections = sorted({row['section'] for row in master
                                   if row['occurrence_key'] == selected['occurrence_key'] and row['section']})
                class_label = ' · '.join(filter(None, (selected['course_code'] or selected['branch_code'],
                                                       selected['batch'], ', '.join(sections) or selected['section'])))
                student_count = student_count or selected.get('student_count')
    faculty_contact = {}
    if faculty_id:
        try:
            faculty_contact = faculty_details(faculty_id)
        except (DatabaseError, ValueError):
            pass
    related_periods = []
    if group:
        related_periods = [session(item) for item in group.occurrences.select_related('withdrawn_by')
                           .exclude(destination_room_key='')]
        related_periods += group.data.get('booking_sessions', []) + group.data.get('withdrawn_sessions', [])
    if role(request.user) == 'HOD':
        related_periods = department_periods(request.user, related_periods)
    related_periods = [
        {**item, 'day': date.fromisoformat(item['date']), 'begin': time.fromisoformat(item['start']),
         'finish': time.fromisoformat(item['end']),
         'new_day': date.fromisoformat(item.get('new_date', item['date'])),
         'new_begin': time.fromisoformat(item.get('new_start', item['start'])),
         'new_finish': time.fromisoformat(item.get('new_end', item['end']))}
        for item in sorted(related_periods, key=lambda item: (item['date'], item['start']))
    ]
    return render(request, 'workspace/transfer_occurrence_details.html', {
        'period': period, 'faculty_id': faculty_id, 'faculty_contact': faculty_contact, 'class_label': class_label, 'student_count': student_count,
        'original': location_label(original) if original else period['original'],
        'destination': location_label(destination) if destination else period['destination'],
        'original_room': original, 'destination_room': destination, 'related_periods': related_periods,
        'destination_timetable_url': timetable_url,
        'affected_start': related_periods[0]['day'] if related_periods else day,
        'affected_end': related_periods[-1]['day'] if related_periods else day,
        'has_rescheduled_periods': any((item['day'], item['begin'], item['finish'])
                                      != (item['new_day'], item['new_begin'], item['new_finish']) for item in related_periods),
        'affected_day_count': len({item['day'] for item in related_periods}),
        'day': day, 'start': time.fromisoformat(period['start']), 'end': time.fromisoformat(period['end']),
        'new_day': date.fromisoformat(period.get('new_date', period['date'])),
        'new_start': time.fromisoformat(period.get('new_start', period['start'])),
        'new_end': time.fromisoformat(period.get('new_end', period['end'])),
        'actor': actor, 'actor_name': actor_name or (actor.get_full_name() or actor.get_username() if actor else ''),
        'actor_role': actor_role, 'performed': performed, 'reason': reason, 'remarks': remarks,
        'history_url': f"{reverse('room_transfer_history')}?open={history_id}#{history_id}"
        if role(request.user) == 'HOD' or allowed(request.user, period['from_room'].split('|')[0]) else '',
        'withdraw_url': withdraw_url if role(request.user) in CLASSROOM_OPERATOR_ROLES and allowed(request.user, period['from_room'].split('|')[0])
        and not period.get('withdrawn') and upcoming(period, local_now()) else '',
    })


@login_required
@require_GET
def destination_timetable(request, kind, pk):
    transfer, group, selected = selected_transfer(request, kind, pk)
    if selected.get('withdrawn') or selected['to_room'] not in cu._load_room_catalog()[1]:
        raise Http404('The destination timetable is no longer available.')

    periods = [session(item) for item in group.occurrences.active().filter(
        destination_room_key=selected['to_room'],
    )] if group else [selected]
    booking_periods = [item for item in (group.data.get('booking_sessions', []) if group else [])
                       if not item.get('withdrawn') and item['to_room'] == selected['to_room']]
    bookings = {booking.pk: booking for booking in ClassroomBooking.objects.filter(
        pk__in=[item['booking_id'] for item in booking_periods], is_active=True, status__in=('confirmed', 'hod_approved'),
    )}
    for item in booking_periods:
        booking = bookings.get(item['booking_id'])
        if booking and (booking.room_key, booking.booking_date.isoformat(), booking.from_time.isoformat(),
                        booking.to_time.isoformat()) == (
                            item['to_room'], item.get('new_date', item['date']),
                            item.get('new_start', item['start']), item.get('new_end', item['end'])):
            periods.append(item)
    if role(request.user) == 'HOD':
        periods = department_periods(request.user, periods)
    selected_id = ('transfer_id', transfer.pk) if transfer else ('booking_id', selected['booking_id'])
    if not any(item.get(selected_id[0]) == selected_id[1] for item in periods):
        raise Http404('The transferred class is no longer active.')

    for item in periods:
        item['destination_day'] = date.fromisoformat(item.get('new_date', item['date']))
        item['destination_start'] = time.fromisoformat(item.get('new_start', item['start']))
        item['destination_end'] = time.fromisoformat(item.get('new_end', item['end']))
    weeks = sorted({item['destination_day'] - timedelta(days=item['destination_day'].weekday()) for item in periods})
    chosen_day = date.fromisoformat(selected.get('new_date', selected['date']))
    chosen_week = chosen_day - timedelta(days=chosen_day.weekday())
    if request.GET.get('week'):
        try:
            chosen_week = date.fromisoformat(request.GET['week'])
        except ValueError as error:
            raise Http404('Invalid timetable week.') from error
        if chosen_week not in weeks:
            raise Http404('This week does not contain a transferred class.')
        chosen_day = min(item['destination_day'] for item in periods
                         if item['destination_day'] - timedelta(days=item['destination_day'].weekday()) == chosen_week)
    week_periods = [item for item in periods if chosen_week <= item['destination_day'] <= chosen_week + timedelta(days=6)]
    base_url = reverse('room_transfer_destination_timetable', args=(kind, pk))
    week_links = []
    for week in weeks:
        query = {'week': week.isoformat()}
        if kind == 'booking':
            query['booking'] = selected['booking_id']
        if request.GET.get('history_query'):
            query['history_query'] = request.GET['history_query']
        week_links.append({'date': week, 'url': base_url + '?' + urlencode(query) + '#transfer-focus',
                           'selected': week == chosen_week})
    request.transfer_destination = {
        'periods': week_periods, 'weeks': week_links,
        'booking_id': selected.get('booking_id') if kind == 'booking' else '',
    }
    query = QueryDict(mutable=True)
    query.update({
        'room': selected['to_room'], 'date': chosen_day.isoformat(), 'timetable_popup': '1',
        'include_weekends': '1' if any(item['destination_day'].weekday() >= 5 for item in week_periods) else '0',
        'include_after_hours': '1' if any(item['destination_start'] < time(8) or item['destination_end'] > time(16)
                                          for item in week_periods) else '0',
    })
    if request.GET.get('history_query'):
        query['history_query'] = request.GET['history_query']
    if kind == 'booking':
        query['booking'] = selected['booking_id']
    request.GET = query
    return cu.class_utilization(request)


def history_room(key, label):
    parts = label.split(' · ')
    if len(parts) == 4 and parts[-1].startswith('Room '):
        return {'name': parts[-1], 'location': ' · '.join(parts[:-1])}
    campus, _, room = key.partition('|')
    building, _, number = room.partition('|')
    return {'name': f'Room {number}' if number else label, 'location': ' · '.join(filter(None, (campus, building)))}


def department_periods(user, periods):
    from .classroom_email import faculty_departments

    department = (user.dept_code or '').strip().casefold()
    if not department or not user.campus:
        return []
    mapping = faculty_departments(item.get('faculty_id') for item in periods if not item.get('department'))
    return [item for item in periods
            if campus_code(item['from_room'].split('|')[0]) == campus_code(user.campus)
            and (item.get('department') or mapping.get(str(item.get('faculty_id', '')).strip(), '')).strip().casefold() == department]


def entry(request, now, periods, copies, group=None):
    data = group.data if group else {}
    first = copies[0] if copies else None
    actor = group.initiated_by if group else None
    campus = group.campus if group else periods[0]['from_room'].split('|')[0]
    if role(request.user) == 'HOD':
        periods = department_periods(request.user, periods)
        if not periods:
            return None
    elif not allowed(request.user, campus):
        return None
    entry_id = f'transfer-group-{group.pk}' if group else f'transfer-single-{first.pk}'
    return_query = request.GET.copy()
    return_query['open'] = entry_id
    periods = sorted(periods, key=lambda item: (item['date'], item['start'], item['subject_code']))
    results = []
    sources, destinations = {}, {}
    for item in periods:
        sources[item['from_room']] = history_room(item['from_room'], item['original'])
        destinations[item['to_room']] = history_room(item['to_room'], item['destination'])
        room = item['from_room'] if item.get('withdrawn') else item['to_room']
        day = date.fromisoformat(item.get('new_date', item['date']))
        start, end = item.get('new_start', item['start']), item.get('new_end', item['end'])
        view_date = item['date'] if item.get('withdrawn') else day.isoformat()
        view_start, view_end = (item['start'], item['end']) if item.get('withdrawn') else (start, end)
        if item.get('withdrawn'):
            view = reverse('class_utilization') + '?' + urlencode({
                'room': room, 'date': view_date, 'timetable_popup': 1,
                'transfer_history': 1, 'transfer_preview': f"{view_start[:5]}-{view_end[:5]}",
                'history_query': return_query.urlencode(),
            })
        else:
            kind, transfer_pk = ('occurrence', item['transfer_id']) if item.get('transfer_id') else (
                'booking', group.pk,
            )
            view = reverse('room_transfer_destination_timetable', args=(kind, transfer_pk))
            if kind == 'booking':
                view += '?' + urlencode({'booking': item['booking_id']})
            view += ('&' if '?' in view else '?') + urlencode({
                'history_query': return_query.urlencode(),
            })
        withdraw_url = ''
        if role(request.user) in CLASSROOM_OPERATOR_ROLES and allowed(request.user, item['from_room'].split('|')[0]) and not item.get('withdrawn') and upcoming(item, now):
            if item.get('transfer_id'):
                withdraw_url = reverse('withdraw_room_transfer', args=('occurrence', item['transfer_id']))
            elif item.get('booking_id') and group:
                withdraw_url = reverse('withdraw_booked_room_transfer', args=(group.pk, item['booking_id']))
        withdrawn_at = item.get('withdrawn_at')
        if isinstance(withdrawn_at, str):
            withdrawn_at = datetime.fromisoformat(withdrawn_at)
        original_day = date.fromisoformat(item['date'])
        results.append({**item, 'view': view, 'view_room': room, 'day': original_day, 'withdraw_url': withdraw_url,
                        'session_expired': not item.get('withdrawn') and not upcoming(item, now),
                        'timing_changed': (item['start'], item['end']) != (start, end),
                        'date_changed': original_day != day,
                        'new_day': day, 'new_timing': f'{start[:5]}–{end[:5]}',
                        'withdrawn_at': withdrawn_at,
                        'timing': f"{item['start'][:5]}–{item['end'][:5]}"})
    active_count = sum(not item.get('withdrawn') and not item['session_expired'] for item in results)
    expired_count = sum(item['session_expired'] for item in results)
    withdrawn_count = sum(bool(item.get('withdrawn')) for item in results)
    eligible = [period for period in results if period['withdraw_url']]
    bulk_url = ''
    if eligible:
        bulk_url = reverse('withdraw_room_transfer', args=('group', group.pk)) if group else eligible[0]['withdraw_url']
    status = ('Withdrawn' if withdrawn_count == len(results) else 'Session expired' if not active_count
              else 'Active' if active_count == len(results) else 'Partly active')
    return {
        'id': entry_id, 'expanded': request.GET.get('open') == entry_id or entry_id in request.GET.getlist('expanded'),
        'at': group.confirmed_at if group else first.transferred_at, 'sessions': results,
        'reason': data.get('reason') or (first.purpose if first else ''),
        'remarks': data.get('remarks') or (first.remarks if first else ''),
        'actor': data.get('transferred_by') or (first.transferred_by_label if first else '')
        or (actor.get_full_name() or actor.get_username() if actor else ''),
        'role': data.get('transferred_by_role') or (first.transferred_by_role if first else ''),
        'label': data.get('label'), 'withdrawn': not active_count, 'active_count': active_count,
        'expired_count': expired_count,
        'status': status, 'sources': list(sources.values()), 'destinations': list(destinations.values()),
        'split_route': len(sources) > 1 or len(destinations) > 1,
        'first_day': results[0]['day'], 'last_day': results[-1]['day'],
        'bulk_url': bulk_url, 'withdrawable_count': len(eligible),
    }


def matches(entry, filters):
    at = entry['at'].date().isoformat()
    if (filters['start'] and at < filters['start']) or (filters['end'] and at > filters['end']):
        return False
    if filters['role'] and filters['role'] != entry['role']:
        return False
    for item in entry['sessions']:
        subject = item['subject_code'] + ' ' + item['subject']
        text = ' '.join([subject, item['faculty'], item['original'], item['destination'],
                         entry['reason'], entry['remarks'], entry['actor']])
        if filters['q'].casefold() in text.casefold():
            return True
    return False


@login_required
@require_GET
def history(request):
    if role(request.user) not in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOI', 'HOD'):
        raise Http404
    filters = {name: request.GET.get(name, '').strip() for name in
               ('q', 'start', 'end', 'role', 'status')}
    now = local_now()
    entries = []
    groups = ClassroomTransferRequest.objects.filter(confirmed_at__isnull=False, campus__iexact=request.user.campus or '').select_related(
        'initiated_by',
    ).prefetch_related('occurrences__withdrawn_by')
    for group in groups:
        occurrences = [item for item in group.occurrences.all() if item.destination_room_key]
        periods = [session(item) for item in occurrences]
        periods.extend(group.data.get('booking_sessions', []))
        periods.extend(group.data.get('withdrawn_sessions', []))
        if periods:
            entries.append(entry(request, now, periods, occurrences, group))
    singles = ClassroomTransfer.objects.filter(request__isnull=True).exclude(destination_room_key='').filter(
        Q(original_room_key__istartswith=(request.user.campus or '') + '|') | Q(destination_room_key__istartswith=(request.user.campus or '') + '|')
    ).select_related('withdrawn_by')
    for item in singles:
        entries.append(entry(request, now, [session(item)], [item]))
    entries = sorted(
        (item for item in entries if item and matches(item, filters)), key=lambda item: item['at'], reverse=True,
    )
    status_counts = {
        'all': len(entries),
        'ongoing': sum(item['active_count'] > 0 and item['expired_count'] == 0
                       and item['status'] != 'Withdrawn' for item in entries),
        'overdue': sum(item['expired_count'] > 0 and item['status'] != 'Withdrawn' for item in entries),
        'completed': sum(item['status'] == 'Withdrawn' for item in entries),
        'cancelled': 0,
    }
    status_options = (
        ('all', 'All Schedules'), ('ongoing', 'Ongoing'), ('overdue', 'Overdue'),
        ('completed', 'Completed'), ('cancelled', 'Cancelled'),
    )
    page_query = request.GET.copy()
    page_query.pop('page', None)
    page_query.pop('open', None)
    page_query.pop('history_scroll', None)
    page_query.pop('expanded', None)
    query = page_query.copy()
    query.pop('status', None)
    summary = []
    selected_status = filters['status'] if filters['status'] in status_counts else ''
    for key, label in status_options:
        tab_query = query.copy()
        if key != 'all':
            tab_query['status'] = key
        summary.append({'key': key, 'label': label, 'count': status_counts[key],
                        'active': selected_status == ('' if key == 'all' else key),
                        'url': '?' + tab_query.urlencode() if tab_query else request.path})
    if selected_status == 'ongoing':
        entries = [item for item in entries if item['active_count'] > 0
                   and item['expired_count'] == 0 and item['status'] != 'Withdrawn']
    elif selected_status == 'overdue':
        entries = [item for item in entries if item['expired_count'] > 0 and item['status'] != 'Withdrawn']
    elif selected_status == 'completed':
        entries = [item for item in entries if item['status'] == 'Withdrawn']
    elif selected_status == 'cancelled':
        entries = []
    paginator = Paginator(entries, 10)
    page = request.GET.get('page')
    if page is None and (opened := request.GET.get('open')):
        page = next((index // paginator.per_page + 1 for index, item in enumerate(entries) if item['id'] == opened), 1)
    return render(request, 'workspace/running_transfer_history.html', {
        'records': paginator.get_page(page),
        'filters': filters, 'page_query': page_query.urlencode(), 'transfer_summary': summary,
    })


def check_original_rooms(catalog, occurrences, periods):
    for date_text in sorted({item['date'] for item in periods}):
        day = date.fromisoformat(date_text)
        master = cu._load_timetable(cu.get_current_semester(day), catalog[1], catalog[2])
        original_keys = {item.occurrence_key for item in occurrences if item.class_date == day}
        original_rows = {
            key: row for row in master if row['weekday'] == cu.DAYS[day.weekday()]
            for key in (row['occurrence_key'], cu.exact_transfer_key(row)) if key in original_keys
        }
        if any(key not in original_rows for key in original_keys) or any(
            original_rows[item.occurrence_key]['room_key'] != item.original_room_key
            for item in occurrences if item.class_date == day
        ):
            raise ValueError('The original timetable has changed.')
        logical_keys = {row['occurrence_key'] for row in original_rows.values()}
        overrides = ClassroomTransfer.objects.active().during(day, day).exclude(pk__in=[item.pk for item in occurrences])
        schedule = [
            row for row in cu.apply_room_transfers(master, overrides, catalog[1], week_start=day)
            if row['weekday'] == cu.DAYS[day.weekday()] and row['occurrence_key'] not in logical_keys
        ]
        for item in (period for period in periods if period['date'] == date_text):
            room = catalog[1].get(item['from_room'])
            start, end = time.fromisoformat(item['start']), time.fromisoformat(item['end'])
            rescheduled = any(item.get('new_' + field, item[field]) != item[field] for field in ('date', 'start', 'end'))
            faculty = cu._normalise(item.get('faculty_id'))
            if rescheduled and faculty not in ('', 'NOT PROVIDED'):
                clash = next((row for row in schedule if cu._normalise(row['instructor_id']) == faculty
                              and time.fromisoformat(row['exact_start']) < end
                              and time.fromisoformat(row['exact_end']) > start), None)
                if clash:
                    raise ValueError(f'{day:%d %b %Y}, {start:%H:%M}–{end:%H:%M}: the faculty member now teaches '
                                     f'{clash["subject_name"]} in Room {clash["room_code"]}.')
            options = availability(
                catalog, {'campus': room['campus_key']}, {'room_key': room['key'], 'occurrence_key': ''},
                day, start, end,
                schedules=schedule, room_key=room['key'], restoring=True, original_room=True,
                excluded_bookings=[period['booking_id'] for period in periods if period.get('booking_id')],
            ) if room else []
            if not options or options[0]['state'] != 'Available':
                reason = options[0]['state'] if options else 'Room is no longer in the active classroom inventory'
                if reason == 'Occupied':
                    overlapping = [row['subject_name'] for row in schedule if row['room_key'] == room['key']
                                   and time.fromisoformat(row['exact_start']) < end
                                   and time.fromisoformat(row['exact_end']) > start]
                    bookings = ClassroomBooking.objects.filter(
                        room_key=room['key'], booking_date=day, is_active=True,
                        status__in=('pending', 'hod_approved', 'confirmed'), from_time__lt=end, to_time__gt=start,
                    ).values_list('title', flat=True)
                    if overlapping:
                        reason = 'Scheduled class: ' + ', '.join(dict.fromkeys(overlapping))
                    elif bookings:
                        reason = 'Overlapping classroom booking: ' + ', '.join(dict.fromkeys(bookings))
                    else:
                        reason = 'Overlapping classroom booking or reservation'
                raise ValueError(f"{item['original']} on {day:%d %b}, {start:%H:%M}–{end:%H:%M}: {reason}.")


@transfer_access
@require_POST
def withdraw(request, kind, pk, booking_id=None):
    try:
        with transaction.atomic():
            lock_bookings()
            if kind in ('group', 'booking'):
                groups = ClassroomTransferRequest.objects.filter(pk=pk, status='completed')
                if kind == 'booking':
                    groups = groups.filter(transfer_type='immediate')
                group = groups.first()
                if not group:
                    raise ValueError('This transfer is no longer available to withdraw.')
                rows = group.occurrences.all() if kind == 'group' else ClassroomTransfer.objects.none()
            elif kind in ('single', 'occurrence'):
                rows = ClassroomTransfer.objects.filter(pk=pk)
                if kind == 'single':
                    rows = rows.filter(request__isnull=True)
                item = rows.select_related('request').first()
                group = item.request if item else None
            else:
                raise ValueError('Invalid transfer.')
            now = local_now()
            active = [item for item in rows.active().exclude(destination_room_key='') if upcoming(session(item), now)]
            booking_sessions = group.data.get('booking_sessions', []) if group else []
            booked = [item for item in booking_sessions if not item.get('withdrawn') and upcoming(item, now)
                      and (kind == 'group' or (kind == 'booking' and item['booking_id'] == booking_id))]
            periods = [session(item) for item in active] + booked
            if not periods:
                raise ValueError('There are no ongoing or upcoming periods to withdraw.')
            if any(not allowed(request.user, item['from_room'].split('|')[0]) for item in periods):
                return JsonResponse({'error': 'This transfer belongs to another campus.'}, status=403)
            catalog = cu._load_room_catalog()
            check_original_rooms(catalog, active, periods)
            for item in booked:
                booking = ClassroomBooking.objects.filter(
                    pk=item['booking_id'], is_active=True, status__in=('confirmed', 'hod_approved'),
                ).first()
                if not booking or (booking.room_key, booking.booking_date.isoformat(),
                                   booking.from_time.isoformat(), booking.to_time.isoformat()) != (
                    item['to_room'], item.get('new_date', item['date']),
                    item.get('new_start', item['start']), item.get('new_end', item['end']),
                ):
                    raise ValueError('A transferred booking has changed. Review it before withdrawing.')
                original = catalog[1][item['from_room']]
                booking.room_key, booking.room_code = original['key'], original['room_code']
                booking.campus_code, booking.building_name = original['campus'], original['building']
                booking.booking_date = date.fromisoformat(item['date'])
                booking.from_time, booking.to_time = time.fromisoformat(item['start']), time.fromisoformat(item['end'])
                booking.semester_flag = item.get('original_semester', booking.semester_flag)
                booking.duration_hours = item.get('original_duration', booking.duration_hours)
                booking.save(update_fields=['room_key', 'room_code', 'campus_code', 'building_name', 'modified_at',
                                            'booking_date', 'from_time', 'to_time', 'semester_flag', 'duration_hours'])
                audit(booking, request.user, role(request.user), 'Room transfer withdrawn', booking.status, item['original'])
            rows.filter(pk__in=[item.pk for item in active]).update(withdrawn_by=request.user, withdrawn_at=now)
            if group:
                actor = request.user.get_full_name() or request.user.get_username()
                for item in booked:
                    item.update(withdrawn=True, withdrawn_at=now.isoformat(), withdrawn_by=actor,
                                withdrawn_by_id=request.user.pk)
                if not group.occurrences.active().exclude(destination_room_key='').exists() and not any(
                    not item.get('withdrawn') for item in booking_sessions
                ):
                    group.status = 'cancelled'
                transfer_audit(group, request.user, 'Withdrawn', periods=[
                    {key: item[key] for key in ('date', 'start', 'end', 'subject_code', 'from_room', 'to_room')}
                    for item in periods
                ])
                group.save()
            event = f'transfer_withdrawal:{kind}:{pk}'
            if booking_id is not None:
                event = f'{event}:{booking_id}'
            operational_email(event, 'transfer_withdrawal', request.user, '', periods)
        return JsonResponse({'message': 'Room transfer withdrawn successfully.'})
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)
    except DatabaseError:
        return JsonResponse({'error': 'The transfer could not be withdrawn. Please try again.'}, status=409)
