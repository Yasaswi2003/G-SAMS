import csv
import json
import logging
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from hashlib import sha256

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.db.models.functions import Trim, Upper
from django.http import HttpResponse, JsonResponse, Http404, HttpResponseBadRequest, HttpResponseForbidden, QueryDict
from django.shortcuts import render, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from usermanagement.models import User, UserGroups, ResearchFaculty
from .models import ClassroomBooking, ClassroomTransfer, RoomMaster, TimeTableMaster
from .booking_workflow import role


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DEFAULT_DAYS = DAYS[:5]
GITAM_DATABASE = "GITAM"
SEMESTER_PATTERN = re.compile(r"^(\d{4})-(\d{4})#(ODD|EVEN)$")
DAY_LABELS = {day.upper(): day for day in DAYS}
TIME_START_DEFAULT = 8
TIME_END_DEFAULT = 16   # 4 PM – default view cap
TIME_END_AFTER_HOURS = 22  # extended cap when user opts in
logger = logging.getLogger(__name__)


def _normalise(value):
    return str(value or "").strip().upper()


def _normalise_semester(value):
    semester = _normalise(value)
    return semester if SEMESTER_PATTERN.fullmatch(semester) else ""


def _semester_sort_key(value):
    match = SEMESTER_PATTERN.fullmatch(value)
    return int(match.group(1)), 0 if match.group(3) == "ODD" else 1


def _semester_choices(values):
    return sorted(
        {semester for semester in (_normalise_semester(value) for value in values) if semester},
        key=_semester_sort_key,
    )


def get_current_semester(today=None):
    """
    Computes the current semester flag based on calendar date.
    July - December (month >= 7): Academic year YYYY-(YYYY+1)#ODD
    January - June (month < 7): Academic year (YYYY-1)-YYYY#EVEN
    """
    today = today or (timezone.localdate() if timezone.is_aware(timezone.now()) else timezone.now().date())
    start_year = today.year if today.month >= 7 else today.year - 1
    term = "ODD" if today.month >= 7 else "EVEN"
    return f"{start_year}-{start_year + 1}#{term}"


def _semester_weeks(bounds):
    if not bounds:
        return {}
    start, end = map(date.fromisoformat, bounds)
    first_monday = start - timedelta(days=start.weekday())
    weeks = {}
    for number, offset in enumerate(range(0, (end - first_monday).days + 1, 7), start=1):
        # Keep the reference date inside the semester even when Week 1 starts in the previous term.
        weeks[f"week-{number}"] = max(start, first_monday + timedelta(days=offset))
    return weeks


def _get_active_semester(semesters, today=None):
    if not semesters:
        return ""
    current = get_current_semester(today)
    return current if current in semesters else semesters[-1]


def _load_teacher_email_map():
    email_map = {}
    try:
        users = User.objects.filter(is_active=True).exclude(email='').values('username', 'emp_id', 'email')
        for u in users:
            if u.get('username'):
                email_map[_normalise(u['username'])] = u['email'].strip()
            if u.get('emp_id'):
                email_map[_normalise(u['emp_id'])] = u['email'].strip()
        rfs = ResearchFaculty.objects.filter(is_active=True).exclude(email='').values('emp_id', 'email')
        for rf in rfs:
            if rf.get('emp_id'):
                email_map[_normalise(rf['emp_id'])] = rf['email'].strip()
    except Exception:
        pass
    return email_map


def _building_key_value(campus, building):
    return "|".join((_normalise(campus), _normalise(building)))


def _building_label(building_code, building_name):
    code = str(building_code or "").strip()
    name = str(building_name or "").strip()
    if code and name and _normalise(code) != _normalise(name):
        return f"{code} ({name})"
    return code or name or "Unknown building"


def _day_headers(days, today=None):
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    headers = []
    for day in days:
        day_date = monday + timedelta(days=DAYS.index(day))
        headers.append({
            "day": day,
            "date": day_date.strftime("%b ") + str(day_date.day),
            "iso_date": day_date.isoformat(),
        })
    return headers


def _room_key_value(campus, building, room_code):
    return "|".join((_normalise(campus), _normalise(building), _normalise(room_code)))


def _room_type_label(record):
    labels = []
    for value in (record.get("room_category"), record.get("theory_lab"), record.get("room_type")):
        label = str(value or "").strip()
        if label and _normalise(label) not in {_normalise(item) for item in labels}:
            labels.append(label)
    return " / ".join(labels) or "Room"


def _room_category(record):
    room_type = _normalise(record.get("room_type"))
    room_category = _normalise(record.get("room_category"))
    theory_lab = _normalise(record.get("theory_lab"))
    room_name = _normalise(record.get("room_name"))
    type_fields = (room_type, room_category)
    if any(re.search(r"(?:^|\W)(?:L\s*1|LEVEL\s*1)(?:\W|$)", value) for value in type_fields):
        return "l1", "L1 Classroom"
    if any(re.search(r"(?:^|\W)(?:L\s*2|LEVEL\s*2)(?:\W|$)", value) for value in type_fields):
        return "l2", "L2 Classroom"
    descriptive = (room_type, room_category, theory_lab, room_name)
    if any("LAB" in value or "LABORATORY" in value for value in descriptive):
        return "lab", "Laboratory"
    if theory_lab == "THEORY" or room_category in {"CLASS ROOM", "CLASSROOM"}:
        return "normal", "Normal Classroom"
    return "unknown", "Other"


REPORT_CATEGORIES = (
    ("classroom", "Class Room", "#E3F2FD"),
    ("general", "General", "#E8F5E9"),
    ("l1", "L1", "#F3E5F5"),
    ("l2", "L2", "#E8EAF6"),
    ("lab", "Labs", "#FFF3E0"),
    ("psychology", "Psychology Lab", "#FCE4EC"),
    ("interview", "Interview Rooms", "#FFFDE7"),
    ("meditation", "Meditation hall", "#E0F7FA"),
    ("hall", "Seminar Hall / Hall", "#FBE9E7"),
    ("staff", "Staff Room", "#F5F5DC"),
)

# Categories counted in the "Total Classrooms" summary card.
TOTAL_CLASSROOM_CATEGORIES = {"classroom", "general", "l1", "l2", "lab"}
RESTROOM_CATEGORIES = {
    "ladies_restroom": "Ladies’ restroom",
    "gents_restroom": "Gents’ restroom",
}


def _report_room_category(record):
    category = _normalise(record.get("room_category"))
    keys = {
        "CLASS ROOM": "classroom", "CLASSROOM": "classroom", "GENERAL": "general",
        "L1": "l1", "L2": "l2", "LAB": "lab", "LABS": "lab", "LABORATORY": "lab",
        "PSYCHOLOGY LAB": "psychology", "INTERVIEW ROOMS": "interview",
        "MEDITATION HALL": "meditation", "HALL": "hall",
        "SEMINAR HALL (GANDHI SABHA)": "hall",
        "STAFF ROOM": "staff", "RESEARCH SCHOLAR ROOM": "research",
        "LADIES TOILET": "ladies_restroom", "LADIES RESTROOM": "ladies_restroom",
        "GENTS TOILET": "gents_restroom", "GENTS RESTROOM": "gents_restroom",
    }
    key = keys.get(category)
    if key == "general":
        descriptors = [_normalise(record.get(field)) for field in ("theory_lab", "room_type", "room_name")]
        if any(re.search(r"\b(?:LAB|LABORATORY|LABORATORIES)\b", value) for value in descriptors):
            return "lab"
        if any(value == "INTERVIEW ROOMS" for value in descriptors):
            return "interview"
        if any(value in {"HALL", "SEMINAR HALL (GANDHI SABHA)"} for value in descriptors):
            return "hall"
    return key


def _room_quality(room):
    return (
        bool(room["building_code"])
        + (room["room_type_label"] != "Room")
        + (room["category_key"] != "unknown")
        + (room["room_name"] != room["room_code"])
        + (room["capacity"] is not None)
    )


def _build_room_catalog(records):
    room_by_key = {}
    aliases = defaultdict(set)
    report_candidates = {}
    report_excluded = set()
    for record in records:
        campus = str(record.get("campus_code") or "").strip()
        building_code = str(record.get("building_code") or "").strip()
        building_name = str(record.get("building_name") or "").strip()
        room_code = str(record.get("room_code") or "").strip()
        room_number = str(record.get("room_number") or "").strip()
        display_code = room_code or room_number
        building_key = building_code or building_name
        if not campus or not display_code:
            continue

        key = _room_key_value(campus, building_key, display_code)
        category_key, category_label = _room_category(record)
        room = {
            "key": key,
            "campus": campus,
            "campus_key": _normalise(campus),
            "building": building_name or building_code or "Unknown building",
            "building_code": building_code,
            "building_key": _building_key_value(campus, building_key),
            "room_code": display_code,
            "room_name": str(record.get("room_name") or "").strip() or display_code,
            "room_type_label": _room_type_label(record),
            "category_key": category_key,
            "category_label": category_label,
            "capacity": record.get("capacity"),
            "floor_code": str(record.get("floor_code") or "").strip(),
            "maintenance": any(str(record.get(field) or "").strip().upper() in {"M", "MAINTENANCE"} for field in ("room_status", "current_status")),
        }
        report_category = _report_room_category(record)
        if not report_category:
            report_excluded.add(key)
        if report_category and (
            key not in report_candidates or _room_quality(room) > report_candidates[key][0]
        ):
            report_candidates[key] = (_room_quality(room), report_category)

        existing = room_by_key.get(key)
        if existing is None:
            room_by_key[key] = room
        elif _room_quality(room) > _room_quality(existing):
            room_by_key[key] = room
        else:
            for field in ("building", "building_code", "room_name", "room_type_label", "category_key", "category_label", "capacity"):
                if (
                    not existing[field]
                    or field == "room_name" and existing[field] == existing["room_code"]
                    or field == "room_type_label" and existing[field] == "Room"
                    or field == "category_key" and existing[field] == "unknown"
                    or field == "category_label" and existing[field] == "Other"
                    or field == "building" and existing[field] == "Unknown building"
                ) and room[field]:
                    existing[field] = room[field]

        for alias in (room_code, room_number, display_code):
            if alias:
                aliases[(_normalise(campus), _normalise(alias))].add(key)

    for key, room in room_by_key.items():
        room["report_category_key"] = None if key in report_excluded else report_candidates.get(key, (0, None))[1]
    rooms = sorted(
        room_by_key.values(),
        key=lambda room: (room["campus"], room["building"], room["room_name"], room["room_code"]),
    )
    return rooms, room_by_key, aliases


def _resolve_room(row, room_by_key, aliases):
    campus = _normalise(row.get("campus_code"))
    room_number = _normalise(row.get("room_number"))
    candidate_keys = set(aliases.get((campus, room_number), ()))
    building = _normalise(row.get("building_name"))
    if building:
        matching_keys = {
            key for key in candidate_keys
            if building in {
                _normalise(room_by_key[key]["building_code"]),
                _normalise(room_by_key[key]["building"]),
            }
        }
        if matching_keys:
            candidate_keys = matching_keys
    if len(candidate_keys) != 1:
        return None
    return room_by_key[next(iter(candidate_keys))]


def _minutes(value):
    return value.hour * 60 + value.minute


def _scheduled_hours_by_day(schedules, selected_days):
    hours_by_day = {day: 0.0 for day in selected_days}
    for row in schedules:
        if row["room_master_match"] and row["weekday"] in hours_by_day:
            hours_by_day[row["weekday"]] += row["duration_minutes"] / 60
    return hours_by_day


def _load_semester_choices():
    values = TimeTableMaster.objects.using(GITAM_DATABASE).exclude(
        sem_flag__isnull=True
    ).values_list("sem_flag", flat=True).distinct()
    return _semester_choices(values)


def active_master_rooms():
    return RoomMaster.objects.using(GITAM_DATABASE).filter(
        is_active=True
    ).exclude(
        room_status__iexact="D"
    ).exclude(
        current_status__iexact="D"
    )


def _load_room_catalog():
    records = active_master_rooms().values(
        "room_code", "room_name", "building_code", "building_name", "campus_code",
        "capacity", "room_status", "current_status", "room_type", "room_category",
        "theory_lab", "room_number", "floor_code",
    )
    return _build_room_catalog(records)


def _campus_filter_options(rooms, campus_codes, selected=''):
    labels = {}
    for campus in [*campus_codes, *(room['campus'] for room in rooms)]:
        campus = campus.strip()
        if campus:
            labels.setdefault(campus.casefold(), campus)
    if selected:
        labels.setdefault(selected.casefold(), selected)
    return sorted(labels.values(), key=str.casefold)


def active_timetable_rows(semester):
    return TimeTableMaster.objects.using(GITAM_DATABASE).annotate(
        semester_key=Upper(Trim("sem_flag")),
        status_key=Upper(Trim("status_flag")),
    ).filter(
        semester_key=semester,
    ).filter(
        Q(status_key="A") | Q(status_key=semester)
    )


def _iter_timetable_rows(queryset, chunk_size=2000):
    """Keep PostgreSQL server-side cursors pinned to one pooled connection."""
    with transaction.atomic(using=GITAM_DATABASE):
        yield from queryset.iterator(chunk_size=chunk_size)


def exact_transfer_key(row):
    return sha256(f"{row['occurrence_key']}:{row['id']}".encode()).hexdigest()


def transfer_reservations(row, transfer, transfers):
    if not transfer.reserved_from or not transfer.reserved_until:
        return []
    sessions = sorted((item.from_time, item.to_time) for item in transfers
                      if item.request_id == transfer.request_id and item.class_date == transfer.class_date
                      and item.destination_room_key == transfer.destination_room_key)
    cursor = transfer.reserved_from
    gaps = []
    for start, end in sessions:
        if cursor < start:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < transfer.reserved_until:
        gaps.append((cursor, transfer.reserved_until))
    return [{
        **row, 'occurrence_key': f'{transfer.occurrence_key}:hold:{index}', 'room_transfer_hold': True, 'transfer_id': None,
        'subject_code': '', 'subject_name': 'Room transfer reservation', 'instructor_id': '', 'instructor_name': '',
        'section': '', 'batch': '', 'start_time': start.strftime('%H:%M'), 'end_time': end.strftime('%H:%M'),
        'exact_start': start.isoformat(), 'exact_end': end.isoformat(),
        'start_minutes': _minutes(start), 'end_minutes': _minutes(end),
        'duration_minutes': _minutes(end) - _minutes(start),
    } for index, (start, end) in enumerate(gaps)]


def apply_room_transfers(schedules, transfers, room_by_key, *, week_start=None):
    transfers = [transfer for transfer in transfers if not transfer.withdrawn_at]
    if not transfers:
        return schedules
    by_occurrence = {transfer.occurrence_key: transfer for transfer in transfers}
    transferred_ids = {transfer.master_timetable_id for transfer in transfers}
    monday = week_start - timedelta(days=week_start.weekday()) if week_start else None
    if monday:
        by_occurrence = {key: transfer for key, transfer in by_occurrence.items()
                         if monday <= transfer.class_date <= monday + timedelta(days=6)}
    # The grid represents shared sections in the same room and period as one class.
    # Resolve older exact overrides back to that shared occurrence before moving rows.
    for row in schedules:
        if row.get('id') in transferred_ids and 'occurrence_key' in row:
            transfer = by_occurrence.get(exact_transfer_key(row))
            if transfer:
                by_occurrence.setdefault(row['occurrence_key'], transfer)
    result = []
    for row in schedules:
        exact = exact_transfer_key(row) if row.get('id') in transferred_ids and 'occurrence_key' in row else None
        transfer = by_occurrence.get(exact) or by_occurrence.get(row.get('occurrence_key'))
        if transfer is None:
            result.append(row)
            continue
        if transfer.destination_date:
            # The original occurrence is suppressed. Its dated replacement is added below.
            continue
        if not transfer.destination_room_key:
            result.append({
                **row, 'room_key': '', 'room_code': '', 'room_name': 'Classroom reassignment required',
                'room_master_match': False, 'transferred': True,
            })
            continue
        room = room_by_key.get(transfer.destination_room_key)
        if room is None:
            result.append(row)
            continue
        moved = {
            **row, 'campus': room['campus'], 'campus_key': room['campus_key'],
            'building': room['building'], 'building_key': room['building_key'],
            'room_code': room['room_code'], 'room_name': room['room_name'],
            'room_key': room['key'], 'room_type_label': room['room_type_label'],
            'room_master_match': True, 'transferred': True,
        }
        moved['transfer_id'] = transfer.pk
        result.append(moved)
        if row.get('id') == transfer.master_timetable_id:
            result.extend(transfer_reservations(moved, transfer, transfers))
    if monday:
        for transfer in transfers:
            day = transfer.destination_date
            room = room_by_key.get(transfer.destination_room_key)
            if not day or not monday <= day <= monday + timedelta(days=6) or not room:
                continue
            start, end = transfer.destination_start, transfer.destination_end
            result.append({
                **transfer.schedule_snapshot, 'weekday': DAYS[day.weekday()],
                'campus': room['campus'], 'campus_key': room['campus_key'],
                'building': room['building'], 'building_key': room['building_key'],
                'room_code': room['room_code'], 'room_name': room['room_name'], 'room_key': room['key'],
                'room_type_label': room['room_type_label'], 'room_master_match': True,
                'start_time': start.strftime('%H:%M'), 'end_time': end.strftime('%H:%M'),
                'exact_start': start.isoformat(), 'exact_end': end.isoformat(),
                'start_minutes': _minutes(start), 'end_minutes': _minutes(end),
                'duration_minutes': _minutes(end) - _minutes(start),
                'transferred': True, 'transfer_id': transfer.pk,
            })
    result.sort(key=lambda row: (DAYS.index(row['weekday']), row['start_minutes'], row.get('id', 0)))
    return result


def _load_timetable(semester, room_by_key, aliases, teacher_email_map=None, *, room_key=None,
                    room_keys=None, occupancy_only=False, week_start=None, faculty_id=None,
                    room_or_faculty_ids=None):
    if week_start is not None:
        monday = week_start - timedelta(days=week_start.weekday())
        overrides = ClassroomTransfer.objects.active().during(monday, monday + timedelta(days=6))
        if faculty_id:
            overrides = overrides.filter(faculty_id__iexact=faculty_id)
        transfers = list(overrides)
        if transfers:
            if occupancy_only:
                schedules = _load_timetable(
                    semester, room_by_key, aliases, teacher_email_map, occupancy_only=True,
                )
                schedules = apply_room_transfers(schedules, transfers, room_by_key, week_start=monday)
                scope = {room_key} if room_key is not None else room_keys
                if scope:
                    schedules = [row for row in schedules if row['room_key'] in scope]
                return [row for row in schedules if row['room_key']]
            schedules = _load_timetable(
                semester, room_by_key, aliases, teacher_email_map, faculty_id=faculty_id,
            )
            schedules = apply_room_transfers(schedules, transfers, room_by_key, week_start=monday)
            scope = {room_key} if room_key is not None else room_keys
            if scope:
                schedules = [row for row in schedules if row['room_key'] in scope]
            if occupancy_only:
                return [row for row in schedules if row['room_key']]
            return schedules

    rows = active_timetable_rows(semester)
    if faculty_id:
        rows = rows.alias(faculty_key=Upper(Trim('empid'))).filter(faculty_key=_normalise(faculty_id))
    if room_key is not None:
        campus = room_by_key[room_key]['campus_key']
        room_numbers = [number for (alias_campus, number), keys in aliases.items() if alias_campus == campus and room_key in keys]
        rows = rows.alias(campus_key=Upper(Trim('campus_code')), room_alias=Upper(Trim('room_number'))).filter(
            campus_key=campus, room_alias__in=room_numbers,
        )
    elif room_keys:
        scoped_keys = set(room_keys)
        campuses = {room_by_key[key]['campus_key'] for key in scoped_keys if key in room_by_key}
        room_numbers = {
            number for (alias_campus, number), keys in aliases.items()
            if keys & scoped_keys and alias_campus in campuses
        }
        scope = Q(campus_key__in=campuses, room_alias__in=room_numbers)
        if room_or_faculty_ids:
            rows = rows.alias(scope_faculty=Upper(Trim('empid')))
            scope |= Q(scope_faculty__in=room_or_faculty_ids)
        rows = rows.alias(campus_key=Upper(Trim('campus_code')), room_alias=Upper(Trim('room_number'))).filter(scope)
    if occupancy_only:
        fields = (
            "id", "subject_code", "weekday", "from_time", "to_time", "dept_code",
            "campus_code", "empid", "room_number", "building_name",
        )
    else:
        fields = (
            "id", "subject_code", "subject_name", "weekday", "from_time", "to_time",
            "section", "semester", "batch", "branch_code", "course_code", "degree_code",
            "dept_code", "college_code", "campus_code", "empid", "empname", "room_number",
            "building_name",
        )
    rows = _iter_timetable_rows(rows.values(*fields), chunk_size=2000)

    teacher_email_map = teacher_email_map or {}
    schedules = []
    seen = set()
    resolved_rooms = {}
    normalised_values = {}
    formatted_times = {}

    def signature_value(value):
        if not isinstance(value, str):
            return value
        if value not in normalised_values:
            normalised_values[value] = _normalise(value)
        return normalised_values[value]

    for row in rows:
        day = DAY_LABELS.get(_normalise(row["weekday"]))
        start, end = row["from_time"], row["to_time"]
        if not day or not isinstance(start, time) or not isinstance(end, time):
            continue
        start_minutes, end_minutes = _minutes(start), _minutes(end)
        if start_minutes >= end_minutes:
            continue

        location = (row["campus_code"], row["building_name"], row["room_number"])
        if location not in resolved_rooms:
            resolved_rooms[location] = _resolve_room(row, room_by_key, aliases)
        room = resolved_rooms[location]
        if room_keys and room_or_faculty_ids is None and (not room or room["key"] not in room_keys):
            continue
        if occupancy_only:
            if room:
                subject_code = str(row["subject_code"] or "").strip() or "N/A"
                schedules.append({
                    "room_key": room["key"], "campus": room["campus"],
                    "campus_key": room["campus_key"], "building": room["building"],
                    "building_key": room["building_key"], "room_code": room["room_code"],
                    "room_name": room["room_name"], "room_type_label": room["room_type_label"],
                    "subject_code": subject_code,
                    "room_master_match": True, "weekday": day,
                    "start_minutes": start_minutes, "end_minutes": end_minutes,
                    "duration_minutes": end_minutes - start_minutes,
                    "dept_code": row["dept_code"],
                    "id": row["id"],
                    "occurrence_key": sha256(json.dumps([
                        semester, room["key"], day, _normalise(row["empid"]),
                        _normalise(subject_code), start.isoformat(), end.isoformat(),
                    ]).encode()).hexdigest(),
                    "exact_start": start.isoformat(), "exact_end": end.isoformat(),
                })
            continue
        campus = room["campus"] if room else str(row["campus_code"] or "").strip()
        building = room["building"] if room else str(row["building_name"] or "").strip()
        room_code = room["room_code"] if room else str(row["room_number"] or "").strip()
        room_name = room["room_name"] if room else room_code
        building_key = room["building_key"] if room else _building_key_value(campus, building)

        empid_str = str(row["empid"] or "").strip()
        empname_str = str(row["empname"] or "").strip()
        for value in (start, end):
            if value not in formatted_times:
                formatted_times[value] = value.strftime("%H:%M")
        t_email = ""
        if empid_str:
            t_email = teacher_email_map.get(_normalise(empid_str), "")
            if not t_email:
                t_email = f"{empid_str}@gitam.edu"

        schedule = {
            "id": row["id"],
            "campus": campus,
            "campus_key": _normalise(campus),
            "building": building or "Unknown building",
            "building_key": building_key,
            "room_code": room_code or "Unknown room",
            "room_name": room_name or "Unknown room",
            "room_type_label": room["room_type_label"] if room else "",
            "room_key": room["key"] if room else "",
            "room_master_match": room is not None,
            "subject_code": str(row["subject_code"] or "").strip() or "N/A",
            "subject_name": str(row["subject_name"] or "").strip() or "Untitled subject",
            "course_code": str(row["course_code"] or "").strip(),
            "section": str(row["section"] or "").strip(),
            "semester": row["semester"],
            "batch": str(row["batch"] or "").strip(),
            "branch_code": str(row["branch_code"] or "").strip(),
            "degree_code": str(row["degree_code"] or "").strip(),
            "dept_code": str(row["dept_code"] or "").strip(),
            "college_code": str(row["college_code"] or "").strip(),
            "instructor_name": empname_str or "Not provided",
            "instructor_id": empid_str or "Not provided",
            "instructor_email": t_email or "Not provided",
            "weekday": day,
            "start_minutes": start_minutes,
            "end_minutes": end_minutes,
            "start_time": formatted_times[start],
            "end_time": formatted_times[end],
            "exact_start": start.isoformat(),
            "exact_end": end.isoformat(),
            "duration_minutes": end_minutes - start_minutes,
        }
        signature = (schedule['room_key'] or location, schedule['exact_start'], schedule['exact_end']) + tuple(
            signature_value(schedule[field])
            for field in (
                "subject_code", "subject_name",
                "course_code", "section", "semester", "batch", "branch_code",
                "degree_code", "dept_code", "college_code", "instructor_id",
                "instructor_name", "weekday",
            )
        )
        if signature in seen:
            continue
        seen.add(signature)
        # The room grid renders a shared class once even when the master lists
        # separate sections in the same room for that faculty, subject and time.
        occurrence = [semester, signature[0], day, _normalise(schedule['instructor_id']),
                      _normalise(schedule['subject_code']), schedule['exact_start'], schedule['exact_end']]
        schedule['occurrence_key'] = sha256(json.dumps(occurrence).encode()).hexdigest()
        schedules.append(schedule)

    if occupancy_only:
        return schedules
    schedules.sort(key=lambda row: (
        DAYS.index(row["weekday"]), row["start_minutes"], row["campus"],
        row["building"], row["room_name"], row["subject_code"],
    ))
    return schedules


def _filters(request, rooms, schedules, semesters, reference_date=None, *, period_semester=None):
    campus_labels = {room["campus_key"]: room["campus"] for room in rooms}
    for row in schedules:
        if row.get("campus_key"):
            campus_labels.setdefault(row["campus_key"], row.get("campus", row["campus_key"]))
    campus_options = [
        {"key": key, "label": campus_labels[key]}
        for key in sorted(campus_labels)
    ]

    selected_campus = _normalise(request.GET.get("campus"))
    if selected_campus not in campus_labels:
        selected_campus = ""
    if not selected_campus and role(request.user) == 'HOD':
        assigned_campus = _normalise(request.user.campus)
        if assigned_campus in campus_labels:
            selected_campus = assigned_campus

    available_rooms = [
        room for room in rooms
        if not selected_campus or room["campus_key"] == selected_campus
    ]
    building_options_by_key = {}
    for room in rooms:
        building_options_by_key.setdefault(room["building_key"], {
            "key": room["building_key"],
            "label": _building_label(room["building_code"], room["building"]),
            "campus_key": room["campus_key"],
        })
    for row in schedules:
        if (
            row["building_key"]
            and row["building_key"] not in building_options_by_key
        ):
            building_label = row.get("building") or row.get("building_key") or "Unknown building"
            building_options_by_key[row["building_key"]] = {
                "key": row["building_key"],
                "label": building_label,
                "campus_key": row.get("campus_key", ""),
            }
    all_buildings = sorted(
        building_options_by_key.values(),
        key=lambda building: (building["label"], building["campus_key"]),
    )
    building_options = [building for building in all_buildings
                        if not selected_campus or building["campus_key"] == selected_campus]

    selected_building = str(request.GET.get("building") or "").strip()
    if not any(building["key"] == selected_building for building in building_options):
        selected_building = ""
    if selected_building:
        available_rooms = [
            room for room in available_rooms
            if room["building_key"] == selected_building
        ]

    floor_rooms = list(available_rooms)
    floor_choices = sorted({room.get('floor_code','') or '__unrecorded__' for room in floor_rooms}) if selected_campus and selected_building else []
    selected_floor = str(request.GET.get('floor') or '')
    requested_room = next((room for room in floor_rooms if room['key']==request.GET.get('room')),None)
    if requested_room and not selected_floor:
        selected_floor = requested_room.get('floor_code','') or '__unrecorded__'
    if selected_floor not in floor_choices:
        selected_floor = ''
    if selected_floor:
        available_rooms = [room for room in available_rooms if (room.get('floor_code','') or '__unrecorded__')==selected_floor]

    room_key = str(request.GET.get("room") or "").strip()
    room_keys = {room["key"] for room in available_rooms}
    selected_room_key = room_key if room_key in room_keys else ""
    if selected_room_key:
        available_rooms = [room for room in available_rooms if room["key"] == selected_room_key]

    # Note: Day filter removed per user request so the full week is shown.
    scoped_schedules = [
        row for row in schedules
        if (not selected_campus or row["campus_key"] == selected_campus)
        and (not selected_building or row["building_key"] == selected_building)
        and (not selected_room_key or row["room_key"] == selected_room_key)
    ]

    search = str(request.GET.get("q") or "").strip()
    if search:
        needle = search.casefold()
        visible_schedules = [
            row for row in scoped_schedules
            if any(needle in str(row[field] or "").casefold() for field in (
                "subject_code", "subject_name", "course_code", "section", "batch",
                "branch_code", "degree_code", "dept_code", "college_code",
                "instructor_name", "instructor_id", "instructor_email",
                "room_code", "room_name", "building", "campus",
            ))
        ]
        schedule_room_keys = {
            row["room_key"] for row in visible_schedules if row["room_key"]
        }
        room_text_matches = {
            room["key"] for room in available_rooms
            if any(needle in str(room[field] or "").casefold() for field in (
                "room_code", "room_name", "building", "campus", "room_type_label",
            ))
        }
        room_matches = schedule_room_keys | room_text_matches
        room_choices = [room for room in available_rooms if room["key"] in room_matches]
    else:
        visible_schedules = scoped_schedules
        room_matches = {room["key"] for room in available_rooms}
        room_choices = available_rooms

    # Follow the viewed date unless a numbered period resolves to a configured semester.
    current_semester = period_semester or get_current_semester(reference_date)
    selected_semester = current_semester if current_semester in semesters else ''

    return {
        "campuses": campus_options,
        "selected_campus": selected_campus,
        "buildings": building_options,
        "all_buildings": all_buildings,
        "selected_building": selected_building,
        "room_choices": room_choices,
        "selected_room_key": selected_room_key,
        "selected_floor":selected_floor, "floor_choices":[{"key":value,"label":value if value != "__unrecorded__" else "Floor not recorded"} for value in floor_choices],
        "search": search,
        "semester_choices": semesters,
        "selected_semester": selected_semester,
        "current_semester": current_semester,
        "classes": visible_schedules,
        "occupancy_classes": scoped_schedules,
        "room_matches": room_matches,
    }


def _csv_response(schedules, semester):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="class-utilization-timetable.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow((
        "Semester", "Campus", "Building", "Room", "Room code", "Room type",
        "Day", "Start", "End", "Duration minutes", "Subject code", "Subject",
        "Course", "Section", "Batch", "Branch", "Degree", "Department",
        "College", "Instructor", "Instructor ID", "Instructor Email", "Matched room master",
        "Updated Time",
    ))
    for row in schedules:
        writer.writerow((
            semester, row["campus"], row["building"], row["room_name"], row["room_code"],
            row["room_type_label"], row["weekday"], row["start_time"], row["end_time"],
            row["duration_minutes"], row["subject_code"], row["subject_name"],
            row["course_code"], row["section"], row["batch"], row["branch_code"],
            row["degree_code"], row["dept_code"], row["college_code"],
            row["instructor_name"], row["instructor_id"], row.get("instructor_email", ""),
            "Yes" if row["room_master_match"] else "No",
            f'{row["start_time"]}–{row["end_time"]}' if row.get("transferred") else "",
        ))
    return response


# Reuse the timetable catalog above; booking endpoints live in the workflow module.
from .booking_workflow import book_classroom, review_classroom_booking, classroom_requests


@login_required
@require_GET
def class_utilization(request):
    from .booking_workflow import CLASSROOM_OPERATOR_ROLES, role
    active_role = role(request.user)
    classroom_operator = active_role in CLASSROOM_OPERATOR_ROLES
    transfer_destination = getattr(request, 'transfer_destination', None)
    revision_context = None
    if request.GET.get('revision'):
        from .booking_revisions import load_draft, RevisionError, return_url
        token = request.GET['revision']
        try:
            draft, revision_booking = load_draft(request, token)
        except RevisionError as error:
            return error.response()
        query = request.GET.copy()
        for name, field in [('campus','campus'),('building','building'),('room','room_key'),('date','booking_date')]:
            if name not in query and draft['fields'].get(field):
                query[name] = str(draft['fields'][field])
        query.setdefault('include_after_hours','0')
        query.pop('booking_id',None)
        request.GET = query
        revision_context = {'token':token,'booking_id':revision_booking.pk,
                            'fields':draft['fields'],'selection':draft.get('selection'),
                            'return_url':return_url(token),'revision':draft['revision']}
    data_errors = []
    try:
        semesters = _load_semester_choices()
    except (DatabaseError, KeyError, TypeError, ValueError):
        logger.exception("Failed to load semester choices from the GITAM database.")
        semesters = []
        data_errors.append("The timetable master could not be loaded from the GITAM database.")

    try:
        rooms, room_by_key, room_aliases = _load_room_catalog()
    except (DatabaseError, KeyError, TypeError, ValueError):
        logger.exception("Failed to load the room catalog from the GITAM database.")
        rooms, room_by_key, room_aliases = [], {}, {}
        data_errors.append("The room master could not be loaded from the GITAM database.")

    if active_role in ('CAMPUS_ADMIN', 'HOI', 'HOD'):
        from .booking_workflow import campus_key
        assigned_campus = campus_key(request.user.campus)
        if assigned_campus:
            rooms = [room for room in rooms if campus_key(room.get('campus')) == assigned_campus]
        room_by_key = {room['key']: room for room in rooms}
        room_aliases = {alias: keys & room_by_key.keys() for alias, keys in room_aliases.items()}

    master_room_by_key, master_room_aliases = room_by_key, room_aliases
    category_info = {key: (label, color) for key, label, color in REPORT_CATEGORIES}
    rooms = [
        {**room, "category_key": room["report_category_key"],
         "category_label": category_info[room["report_category_key"]][0]}
        for room in rooms if room.get("report_category_key") in category_info
    ]
    room_by_key = {room["key"]: room for room in rooms}
    room_aliases = {alias: keys & room_by_key.keys() for alias, keys in room_aliases.items()}

    from .booking_workflow import visible
    selected_booking = None
    selected_date = None
    if request.GET.get('booking_id'):
        booking_id = request.GET['booking_id']
        if not booking_id.isdigit():
            raise Http404('Booking not found.')
        selected_booking = get_object_or_404(visible(request.user, active_role), pk=int(booking_id))
        room = room_by_key.get(selected_booking.room_key)
        if room is None:
            room = _resolve_room({'campus_code':selected_booking.campus_code, 'building_name':selected_booking.building_name, 'room_number':selected_booking.room_code},room_by_key,room_aliases)
        if room is None:
            raise Http404('The booked classroom is not present in the active room master.')
        params = request.GET.copy()
        for name, value in {'campus':room['campus_key'], 'building':room['building_key'], 'room':room['key'], 'date':selected_booking.booking_date.isoformat()}.items():
            params[name] = value
        params.pop('q',None)
        params['semester'] = get_current_semester(selected_booking.booking_date)
        request.GET = params
    if request.GET.get('date'):
        try:
            selected_date = date.fromisoformat(request.GET['date'])
        except ValueError:
            return HttpResponseBadRequest('Choose a valid timetable date (YYYY-MM-DD).')

    selected_maintenance = None
    maintenance_focus = request.GET.get('maintenance_focus')
    if maintenance_focus:
        if active_role not in ('ADMIN', 'CAMPUS_ADMIN', 'HOSPITALITY', 'HOI', 'HOD'):
            return HttpResponseForbidden('Maintenance details require HOSPITALITY, HOI or Admin access.')
        if not maintenance_focus.isascii() or not maintenance_focus.isdecimal() or len(maintenance_focus) > 18:
            raise Http404('Maintenance schedule not found.')
        from .models import ClassroomMaintenance
        record = get_object_or_404(
            ClassroomMaintenance, pk=int(maintenance_focus), rooms__room_key=request.GET.get('room', ''),
            campus__iexact=request.user.campus or '',
        )
        focus_room = room_by_key.get(request.GET.get('room', ''))
        if not focus_room or not selected_date:
            raise Http404('Maintenance timetable location not found.')
        selected_maintenance = record.windows.select_related('maintenance').filter(
            date=selected_date,
        ).order_by('start', 'end').first()
        if selected_maintenance is None:
            raise Http404('Maintenance period not found.')
        query = request.GET.copy()
        query.update({'campus': focus_room['campus_key'], 'building': focus_room['building_key'],
                      'floor': focus_room.get('floor_code') or '__unrecorded__'})
        if selected_date.weekday() >= 5:
            query['include_weekends'] = '1'
        request.GET = query

    now = timezone.now()
    if timezone.is_aware(now):
        now = timezone.localtime(now)
    today = now.date()
    current_minutes = _minutes(now.time())
    current_term = get_current_semester(today)
    requested_period = request.GET.get("period", "current")
    reference_day = selected_date or today
    semester_dates = settings.CLASS_UTILIZATION_SEMESTER_DATES
    period_semester = None
    if requested_period.startswith("week-"):
        semester = _normalise_semester(request.GET.get("semester")) or current_term
        requested_day = _semester_weeks(semester_dates.get(semester)).get(requested_period)
        if requested_day is not None:
            monday = requested_day - timedelta(days=requested_day.weekday())
            if selected_date is None or monday <= selected_date <= monday + timedelta(days=6):
                period_semester = semester
                reference_day = selected_date or requested_day
    elif not selected_date and requested_period in {"past", "next"}:
        offset = -7 if requested_period == "past" else 7
        reference_day += timedelta(days=offset - today.weekday())
    preview_periods = []
    if selected_date and request.GET.get('room') in room_by_key and classroom_operator:
        for span in request.GET.get('transfer_preview', '').split(',')[:24]:
            if re.fullmatch(r'\d{2}:\d{2}-\d{2}:\d{2}', span):
                try:
                    start, end = (time.fromisoformat(value) for value in span.split('-'))
                except ValueError:
                    continue
                preview_periods.append((_minutes(start), _minutes(end)))
    week_start = reference_day - timedelta(days=reference_day.weekday())
    week_end = week_start + timedelta(days=6)
    viewed_term = period_semester or get_current_semester(reference_day)
    period_weeks = _semester_weeks(semester_dates.get(viewed_term))
    selected_period = "current"
    next_monday = today + timedelta(days=7 - today.weekday())
    if not period_semester and week_start == next_monday:
        selected_period = "next"
    elif period_semester or viewed_term != current_term or not week_start <= today <= week_end:
        selected_period = next(
            (value for value, day in period_weeks.items() if week_start <= day <= week_end),
            "current",
        )
    from .holidays import closures_on, day_annotations, year_available
    teacher_emails = _load_teacher_email_map()

    # Resolve trusted deep links (booking/revision) from the actual room catalog.
    linked_room = room_by_key.get(request.GET.get('room',''))
    if linked_room:
        query = request.GET.copy()
        query.setdefault('campus',linked_room['campus'])
        query.setdefault('building',linked_room['building_key'])
        query.setdefault('floor',linked_room.get('floor_code','') or '__unrecorded__')
        request.GET = query

    filters = _filters(request, rooms, [], semesters, reference_date=reference_day,
                       period_semester=period_semester)
    revision_popup = revision_context is not None and request.GET.get('revision_popup') == '1'
    maintenance_picker = request.GET.get('maintenance_picker') == '1'
    if maintenance_picker and not classroom_operator:
        return HttpResponseForbidden('Classroom maintenance requires HOSPITALITY or Admin access.')
    timetable_popup = not revision_popup and (maintenance_picker or request.GET.get('timetable_popup') == '1' and bool(filters['selected_room_key']))
    transfer_history_view = bool(timetable_popup and not maintenance_picker and preview_periods
                                 and request.GET.get('transfer_history') == '1')
    compact_schedule = (
        not filters['selected_room_key'] and not filters['search']
        and not timetable_popup and not revision_popup and not transfer_destination
        and request.GET.get('export') != 'csv'
    )
    render_timetable = bool(filters['selected_room_key']) or maintenance_picker
    scoped_room = filters['selected_room_key'] if timetable_popup or revision_popup else ''
    timetable_scope = {'room_key': scoped_room} if scoped_room else (
        {'room_keys': {room['key'] for room in filters['room_choices']}}
        if filters['selected_building'] else {}
    )
    schedules = []
    if filters["selected_semester"]:
        try:
            schedules = _load_timetable(
                filters["selected_semester"], master_room_by_key, master_room_aliases,
                teacher_emails, week_start=week_start, occupancy_only=compact_schedule,
                **timetable_scope
            )
        except (DatabaseError, KeyError, TypeError, ValueError):
            logger.exception(
                "Failed to load timetable rows for term %s from the GITAM database.",
                filters["selected_semester"],
            )
            data_errors.append("The selected timetable term could not be loaded.")

    schedules = [row for row in schedules if row.get('room_key') in room_by_key]
    timetabled_room_keys = {row["room_key"] for row in schedules}
    card_schedules = schedules
    if not scoped_room and (filters['selected_semester'] != current_term
                            or not week_start <= today <= week_end):
        try:
            card_schedules = _load_timetable(
                current_term, room_by_key, room_aliases, teacher_emails, week_start=today,
                occupancy_only=compact_schedule,
            )
        except (DatabaseError, KeyError, TypeError, ValueError):
            card_schedules = []
            data_errors.append('Current room availability could not be fully checked.')
    week_dates = {day: week_start + timedelta(days=index) for index, day in enumerate(DAYS)}
    campuses = {room['campus'] for room in rooms} | {row.get('campus', '') for row in schedules}
    closed_days = {(day, campus) for day, day_date in week_dates.items() for campus in campuses
                   if closures_on(day_date, campus)}
    if period_semester:
        term_start, term_end = map(date.fromisoformat, semester_dates[period_semester])
        term_days = {day for day, day_date in week_dates.items() if term_start <= day_date <= term_end}
    else:
        term_days = {day for day, day_date in week_dates.items() if get_current_semester(day_date) == viewed_term}
    schedules = [
        row for row in schedules
        if row['weekday'] in term_days
        and (row['weekday'], row.get('campus', '')) not in closed_days
    ]
    filters = _filters(request, rooms, schedules, semesters, reference_date=reference_day,
                       period_semester=period_semester)
    selected_semester = filters["selected_semester"]
    master_buildings = {room['building_key'] for room in rooms}
    filters['buildings'] = [building for building in filters['buildings'] if building['key'] in master_buildings]
    if not selected_semester:
        data_errors.append('Timetable data for '+filters['current_semester']+' is unavailable. No other semester has been substituted.')
    if request.GET.get("export") == "csv":
        return _csv_response(filters["classes"], selected_semester)

    search = filters["search"].casefold()
    candidate_room_keys = filters["room_matches"]
    if not search:
        candidate_room_keys = {room["key"] for room in filters["room_choices"]}
    ordered_candidate_room_keys = sorted(candidate_room_keys)

    range_start, range_end = week_start, week_end
    room_by_key = {room["key"]: room for room in rooms}

    from .booking_workflow import can_request_booking, visible
    booking_role = active_role
    transfer_picker_requested = request.GET.get('transfer') == 'running'
    transfer_picker = (
        transfer_picker_requested and classroom_operator
        and bool(filters['selected_room_key']) and not maintenance_picker and not revision_popup
        and not transfer_history_view
    )
    transfer_picker_error = ''
    transfer_booking_preview = False
    if (transfer_picker or preview_periods) and classroom_operator:
        from .running_transfer import campus_code
        source_room = room_by_key.get(filters['selected_room_key'])
        same_campus = booking_role == 'ADMIN' or bool(request.user.campus and source_room
                           and campus_code(request.user.campus) == campus_code(source_room['campus_key']))
        transfer_picker = transfer_picker and same_campus
        transfer_booking_preview = bool(preview_periods and same_campus)
        if transfer_picker_requested and not same_campus:
            assigned = request.user.campus or 'your assigned campus'
            source_campus = source_room['campus_key'] if source_room else 'this room'
            transfer_picker_error = (
                f'Room transfers can only be started from rooms on your assigned campus ({assigned}). '
                f'This room belongs to {source_campus}.'
            )
    elif transfer_picker_requested and classroom_operator:
        transfer_picker_error = 'Room transfer selection could not start. Select a room and try again.'
    is_reviewer = booking_role == 'HOSPITALITY'
    pending_requests_count = visible(request.user, booking_role).filter(
        booking_source='hod_request', status='pending',
    ).count() if is_reviewer else 0

    booking_events = []
    blocking_events = []
    transfer_out = []
    if selected_semester:
        try:
            from .room_transfer_history import active_booked_transfers
            transferred_bookings = active_booked_transfers(range_start, range_end)
            original_bookings = active_booked_transfers(range_start, range_end, original_dates=True)
            booking_scope = visible(request.user, booking_role)
            if classroom_operator and (transfer_picker or transfer_booking_preview):
                booking_scope = ClassroomBooking.objects.filter(status='confirmed')
            elif booking_role == 'HOSPITALITY' and transferred_bookings:
                booking_scope = booking_scope | ClassroomBooking.objects.filter(
                    pk__in=transferred_bookings, campus_code__iexact=request.user.campus, status='confirmed',
                )
            if transfer_destination:
                focus_booking_ids = [item['booking_id'] for item in transfer_destination['periods']
                                     if item.get('booking_id')]
                booking_scope = booking_scope | ClassroomBooking.objects.filter(
                    pk__in=focus_booking_ids, is_active=True, status='confirmed',
                )
            original_scope = booking_scope
            if booking_role == 'HOSPITALITY' and request.user.campus:
                from .running_transfer import campus_code
                origin_ids = [pk for pk, (_, period) in original_bookings.items()
                              if campus_code(period['from_room'].split('|')[0]) == campus_code(request.user.campus)]
                original_scope = original_scope | ClassroomBooking.objects.filter(pk__in=origin_ids, status='confirmed')
            for booking in original_scope.filter(pk__in=original_bookings, is_active=True, status='confirmed'):
                group_id, period = original_bookings[booking.pk]
                if (period['from_room'] not in candidate_room_keys
                        or (booking.room_key, booking.booking_date.isoformat(), booking.from_time.isoformat(),
                            booking.to_time.isoformat()) != (
                            period['to_room'], period.get('new_date', period['date']),
                            period.get('new_start', period['start']), period.get('new_end', period['end']))):
                    continue
                transfer_out.append({
                    'room_key': period['from_room'], 'weekday': DAYS[date.fromisoformat(period['date']).weekday()],
                    'start_minutes': _minutes(time.fromisoformat(period['start'])),
                    'end_minutes': _minutes(time.fromisoformat(period['end'])),
                    'subject_code': period['subject_code'], 'faculty': period['faculty'],
                    'faculty_id': period.get('faculty_id', ''),
                    'group_id': group_id, 'booking_id': booking.pk,
                })
            for transfer in ClassroomTransfer.objects.active().filter(
                class_date__range=(range_start, range_end), original_room_key__in=candidate_room_keys,
            ).exclude(destination_room_key=''):
                transfer_out.append({
                    'room_key': transfer.original_room_key, 'weekday': DAYS[transfer.class_date.weekday()],
                    'start_minutes': _minutes(transfer.from_time), 'end_minutes': _minutes(transfer.to_time),
                    'subject_code': transfer.subject_code, 'faculty': transfer.faculty_name,
                    'faculty_id': transfer.faculty_id,
                    'transfer_id': transfer.pk,
                })
            bookings = booking_scope.select_related(None).select_related(
                'booked_by', 'reviewed_by',
            ).prefetch_related(None).filter(
                booking_date__range=(range_start, range_end),
                is_active=True,
            ).exclude(status='withdrawn').exclude(status='pending', booking_source='hod_request')

            for booking in bookings:
                matching_rooms = [
                    room for room in rooms
                    if room["key"] == booking.room_key or (room["campus_key"] == _normalise(booking.campus_code)
                    and _normalise(room["room_code"]) == _normalise(booking.room_code)
                    and _normalise(booking.building_name) in {
                        _normalise(room["building"]),
                        _normalise(room["building_code"]),
                    })
                ]
                if len(matching_rooms) != 1:
                    continue
                room = matching_rooms[0]
                if room["key"] not in candidate_room_keys:
                    continue
                booked_by = booking.booked_by
                t_name = booking.teacher_name or (booked_by.get_full_name() if booked_by else "") or (booked_by.get_username() if booked_by else "") or "Not provided"
                t_id = booking.teacher_id or (booked_by.get_username() if booked_by else "") or "Not provided"
                t_email = booking.teacher_email or (booked_by.email if booked_by else "") or (f"{t_id}@gitam.edu" if t_id != "Not provided" else "Not provided")
                sub_code = booking.subject_code or "N/A"
                sub_name = booking.subject_name or booking.title or "N/A"
                transfer_group, transfer_period = transferred_bookings.get(booking.pk, (None, {}))
                if (booking.status != 'confirmed' or transfer_period.get('to_room') != room['key']
                        or transfer_period.get('new_date', transfer_period.get('date')) != booking.booking_date.isoformat()
                        or transfer_period.get('new_start', transfer_period.get('start')) != booking.from_time.isoformat()
                        or transfer_period.get('new_end', transfer_period.get('end')) != booking.to_time.isoformat()):
                    transfer_group = None

                booking_events.append({
                    "id": booking.id,
                    "transfer_group": transfer_group,
                    "room_key": room["key"],
                    "weekday": DAYS[booking.booking_date.weekday()],
                    "booking_date": booking.booking_date.isoformat(),
                    "start_minutes": _minutes(booking.from_time),
                    "end_minutes": _minutes(booking.to_time),
                    "start_time": booking.from_time.strftime("%H:%M"),
                    "end_time": booking.to_time.strftime("%H:%M"),
                    "duration_hours": booking.duration_hours,
                    "title": booking.title,
                    "purpose": booking.purpose,
                    "details": booking.details,
                    "teacher_name": t_name,
                    "teacher_id": t_id,
                    "teacher_email": t_email,
                    "subject_code": sub_code,
                    "subject_name": sub_name,
                    "status": booking.status,
                    "status_label": booking.management_status_label,
                    "campus": booking.campus_code,
                    "building": booking.building_name,
                    "review_comment": booking.review_comment,
                    "reviewed_by": booking.reviewed_by.get_full_name() or booking.reviewed_by.username if booking.reviewed_by else '',
                    "reviewed_at": booking.reviewed_at.strftime('%d %b %Y %H:%M') if booking.reviewed_at else '',
                    "admin_comment": booking.admin_comment,
                    "can_review": False,
                    "room_name": room["room_name"],
                    "room_code": room["room_code"],
                    "category_key": room["category_key"],
                })
        except DatabaseError:
            data_errors.append("Classroom bookings could not be loaded from the application database.")

    try:
        for held in ClassroomBooking.objects.filter(
            booking_date__range=(range_start, range_end), is_active=True,
            status__in=['pending', 'hod_approved', 'confirmed'],
        ).exclude(status='pending', booking_source='hod_request').only(
            'room_key', 'campus_code', 'building_name', 'room_code', 'booking_date', 'from_time', 'to_time', 'status'
        ):
            room = room_by_key.get(held.room_key) or _resolve_room({'campus_code':held.campus_code,'building_name':held.building_name,'room_number':held.room_code},room_by_key,room_aliases)
            if room and room['key'] in candidate_room_keys:
                blocking_events.append({'room_key':room['key'],'weekday':DAYS[held.booking_date.weekday()],'start_minutes':_minutes(held.from_time),'end_minutes':_minutes(held.to_time),'status':held.status})
    except DatabaseError:
        data_errors.append('Reservation availability could not be loaded.')

    room_by_key = {room["key"]: room for room in rooms}
    candidate_rooms = len(candidate_room_keys)
    booking_room_catalog = [
        room_by_key[key] for key in sorted(candidate_room_keys) if key in room_by_key
    ]
    room_indexes = {
        room["key"]: index for index, room in enumerate(booking_room_catalog)
    }

    # Weekends toggle: default Monday to Friday; if requested, include Saturday and Sunday
    include_weekends = request.GET.get("include_weekends") in ("1", "true", "on", "yes")
    if transfer_history_view:
        include_weekends = selected_date.weekday() >= 5
    visible_days = DAYS if include_weekends else DEFAULT_DAYS
    selected_days = visible_days

    # After-hours toggle: default 8 AM – 4 PM; if requested, extend to 10 PM
    include_after_hours = request.GET.get("include_after_hours") in ("1", "true", "on", "yes")
    if transfer_history_view:
        include_after_hours = any(start < TIME_START_DEFAULT * 60 or end > TIME_END_DEFAULT * 60
                                  for start, end in preview_periods)
    effective_time_end = TIME_END_AFTER_HOURS if include_after_hours else TIME_END_DEFAULT

    hours_by_day = _scheduled_hours_by_day(filters["classes"], selected_days)
    for booking in blocking_events:
        if booking["status"] == "confirmed" and booking["weekday"] in hours_by_day:
            hours_by_day[booking["weekday"]] += (
                booking["end_minutes"] - booking["start_minutes"]
            ) / 60
    scheduled_hours = sum(hours_by_day.values())
    busiest_day = max(hours_by_day, key=hours_by_day.get) if any(hours_by_day.values()) else "—"

    timed_schedules = [*schedules, *transfer_out] if render_timetable else []
    if timed_schedules:
        grid_start = min(
            TIME_START_DEFAULT,
            min(row["start_minutes"] // 60 for row in timed_schedules),
        )
        # Cap grid_end to effective_time_end unless a class runs past it
        actual_end = max((row["end_minutes"] + 59) // 60 for row in timed_schedules)
        grid_end = max(effective_time_end, min(actual_end, effective_time_end))
        # If include_after_hours, also include any class that goes beyond 4 PM
        if include_after_hours:
            grid_end = max(grid_end, actual_end)
    else:
        grid_start, grid_end = TIME_START_DEFAULT, effective_time_end
    if not include_after_hours:
        grid_start, grid_end = TIME_START_DEFAULT, TIME_END_DEFAULT
    elif transfer_history_view:
        grid_start = min(grid_start, min(start // 60 for start, _ in preview_periods))
        grid_end = max(grid_end, max((end + 59) // 60 for _, end in preview_periods))
    if transfer_destination:
        grid_start = min(grid_start, min(_minutes(item['destination_start']) // 60
                                         for item in transfer_destination['periods']))
        grid_end = max(grid_end, max((_minutes(item['destination_end']) + 59) // 60
                                     for item in transfer_destination['periods']))
    summary_grid_start, summary_grid_end = grid_start, grid_end
    if selected_maintenance:
        grid_start = min(grid_start, selected_maintenance.start.hour)
        grid_end = max(grid_end, (_minutes(selected_maintenance.end) + 59) // 60)
    grid_end = max(grid_end, grid_start + 1)

    occupancy = defaultdict(list)
    for row in filters["occupancy_classes"]:
        if row["room_key"]:
            occupancy[(row["room_key"], row["weekday"])].append(row)
    classes_by_day = defaultdict(list)
    if render_timetable:
        for row in filters["classes"]:
            classes_by_day[row["weekday"]].append(row)
    blocking_by_room_day = defaultdict(list)
    for booking in blocking_events:
        blocking_by_room_day[(booking["room_key"], booking["weekday"])].append(booking)

    available_room_keys = set()
    from .classroom_maintenance import available_reasons, floor_undo_token, window_map
    maintenance_rooms = {room['key'] for room in rooms
                         if not filters['selected_campus'] or room['campus_key'] == filters['selected_campus']}
    maintenance_windows = window_map(week_start, week_end, maintenance_rooms)
    if render_timetable:
        for room_key in candidate_room_keys:
            if room_by_key[room_key].get('maintenance'):
                continue
            for day in selected_days:
                if (day, room_by_key[room_key]['campus']) in closed_days:
                    continue
                day_events = occupancy.get((room_key, day), [])
                if any(not any(
                    _minutes(window.start) < (hour + 1) * 60 and _minutes(window.end) > hour * 60
                    for window in maintenance_windows.get((room_key, week_start + timedelta(days=DAYS.index(day))), ())
                ) and not any(
                    event["start_minutes"] < (hour + 1) * 60
                    and event["end_minutes"] > hour * 60
                    for event in day_events
                ) and not any(
                    booking["room_key"] == room_key
                    and booking["weekday"] == day
                    and booking["start_minutes"] < (hour + 1) * 60
                    and booking["end_minutes"] > hour * 60
                    for booking in blocking_by_room_day.get((room_key, day), ())
                ) for hour in range(summary_grid_start, summary_grid_end)):
                    available_room_keys.add(room_key)
                    break
    classify_room_cards = bool(filters['selected_building'] and not filters['selected_room_key'])
    rooms_with_open_slots = set()
    rooms_with_booked_slots = set()
    maintenance_selection_days = set()
    grid_rows = []
    campuses_in_view = {room_by_key[key]['campus'] for key in candidate_room_keys if key in room_by_key}
    annotations = {day: day_annotations(week_dates[day], campuses_in_view) for day in visible_days}
    if classify_room_cards and not render_timetable:
        for hour in range(summary_grid_start, summary_grid_end):
            for day in selected_days:
                booking_date = week_dates[day]
                classify_slot = booking_date > today or (
                    booking_date == today and (hour + 1) * 60 > current_minutes
                )
                if not classify_slot:
                    continue
                start_minutes, end_minutes = hour * 60, (hour + 1) * 60
                scheduled_keys = {
                    key for key in candidate_room_keys
                    if any(event['start_minutes'] < end_minutes and event['end_minutes'] > start_minutes
                           for event in occupancy.get((key, day), ()))
                }
                approved_keys = {
                    event['room_key'] for event in blocking_events
                    if event['status'] in ('hod_approved', 'confirmed') and event['weekday'] == day
                    and event['start_minutes'] < end_minutes and event['end_minutes'] > start_minutes
                }
                rooms_with_booked_slots.update(
                    key for key in scheduled_keys | approved_keys
                    if (day, room_by_key[key]['campus']) not in closed_days
                )
                if booking_date == today and hour * 60 < current_minutes:
                    continue
                unavailable_keys = scheduled_keys | {
                    event['room_key'] for event in blocking_events
                    if event['weekday'] == day and event['start_minutes'] < end_minutes
                    and event['end_minutes'] > start_minutes
                } | {
                    event['room_key'] for event in booking_events
                    if event['status'] in ('pending', 'hod_approved', 'confirmed')
                    and event['weekday'] == day and event['start_minutes'] < end_minutes
                    and event['end_minutes'] > start_minutes
                } | {
                    key for key in candidate_room_keys
                    if any(_minutes(window.start) < end_minutes and _minutes(window.end) > start_minutes
                           for window in maintenance_windows.get((key, booking_date), ()))
                }
                rooms_with_open_slots.update(
                    key for key in candidate_room_keys
                    if key not in unavailable_keys and not room_by_key[key].get('maintenance')
                    and (day, room_by_key[key]['campus']) not in closed_days
                )

    for hour in (range(grid_start, grid_end) if render_timetable else ()):
        grid_row = {
            "label": f"{hour:02d}:00 - {hour + 1:02d}:00",
            "start_time": f"{hour:02d}:00",
            "end_time": f"{hour + 1:02d}:00",
            "cells": [],
        }
        for day in visible_days:
            booking_date = week_dates[day]
            # Collect all matching events for this hour/day slot
            raw_events = [
                event for event in classes_by_day[day]
                if event["start_minutes"] < (hour + 1) * 60
                and event["end_minutes"] > hour * 60
            ]
            # Deduplicate: same subject_code + instructor in same slot = same class
            seen_events = set()
            events = []
            for event in raw_events:
                dedup_key = (
                    event.get("subject_code", ""),
                    event.get("instructor_id", ""),
                    event.get("room_code", ""),
                    event.get("start_minutes"),
                    event.get("end_minutes"),
                )
                if dedup_key not in seen_events:
                    seen_events.add(dedup_key)
                    events.append(event)
            cell_bookings = [
                booking for booking in booking_events
                if booking["weekday"] == day
                and booking["start_minutes"] < (hour + 1) * 60
                and booking["end_minutes"] > hour * 60
            ]
            busy_room_keys = {
                room_key for room_key in candidate_room_keys
                if any(
                    event["start_minutes"] < (hour + 1) * 60
                    and event["end_minutes"] > hour * 60
                    for event in occupancy.get((room_key, day), [])
                )
            }
            classify_slot = classify_room_cards and (
                booking_date > today or booking_date == today and (hour + 1) * 60 > current_minutes
            )
            if classify_slot:
                booked_keys = busy_room_keys | {
                    booking['room_key'] for booking in blocking_events
                    if booking['status'] in ('hod_approved', 'confirmed') and booking['weekday'] == day
                    and booking['start_minutes'] < (hour + 1) * 60 and booking['end_minutes'] > hour * 60
                }
                rooms_with_booked_slots.update(
                    key for key in booked_keys if (day, room_by_key[key]['campus']) not in closed_days
                )
            busy_room_keys.update(booking['room_key'] for booking in cell_bookings if booking['status'] in ('pending','hod_approved','confirmed'))
            busy_room_keys.update(booking['room_key'] for booking in blocking_events if booking['weekday'] == day and booking['start_minutes'] < (hour+1)*60 and booking['end_minutes'] > hour*60)
            maintenance_keys = {
                key for key in candidate_room_keys
                if any(_minutes(window.start) < (hour + 1) * 60 and _minutes(window.end) > hour * 60
                       for window in maintenance_windows.get((key, booking_date), ()))
            }
            busy_room_keys.update(maintenance_keys)
            free_rooms = [
                room_by_key[key] for key in ordered_candidate_room_keys
                if key not in busy_room_keys and key in room_by_key and not room_by_key[key].get('maintenance')
                and (day, room_by_key[key]['campus']) not in closed_days
            ]
            if classify_slot and (booking_date > today or hour * 60 >= current_minutes):
                rooms_with_open_slots.update(room['key'] for room in free_rooms)
            elapsed_minutes = 24 * 60 if booking_date < today else current_minutes if booking_date == today else -1
            day_info = annotations[day]
            maintenance_available = (
                classroom_operator and bool(filters['selected_room_key']) and not maintenance_picker
                and not transfer_destination
                and (not selected_maintenance or TIME_START_DEFAULT <= hour < effective_time_end)
                and not day_info['is_holiday'] and (booking_date > today or booking_date == today and hour*60 >= current_minutes)
                and any(room['key'] == filters['selected_room_key'] for room in free_rooms)
            )
            if maintenance_available:
                maintenance_selection_days.add(booking_date.isoformat())
            display_bookings = [
                dict(booking, elapsed=booking['status'] in ('hod_approved','confirmed')
                     and booking['end_minutes'] <= elapsed_minutes)
                for booking in cell_bookings
            ]
            display_events = [
                dict(
                    event,
                    elapsed=event['end_minutes'] <= elapsed_minutes,
                    in_session=booking_date == today and event['start_minutes'] <= current_minutes < event['end_minutes'],
                    faculty_initials=''.join(part[0].upper() for part in (event.get('instructor_name') or '').split()[:2]),
                )
                for event in events
            ]
            if transfer_destination:
                focus_periods = [item for item in transfer_destination['periods']
                                 if item['destination_day'] == booking_date]
                for item in display_events:
                    item['transfer_focused'] = any(period.get('transfer_id') == item.get('transfer_id')
                                                   for period in focus_periods if period.get('transfer_id'))
                for item in display_bookings:
                    item['transfer_focused'] = any(period.get('booking_id') == item['id']
                                                   for period in focus_periods if period.get('booking_id'))
            historical_events = [
                event for event in transfer_out
                if event['weekday'] == day and event['start_minutes'] < (hour + 1) * 60
                and event['end_minutes'] > hour * 60
            ]
            if transfer_picker and not day_info['is_holiday']:
                source_room = room_by_key.get(filters['selected_room_key'])
                if source_room and not source_room['maintenance']:
                    windows = maintenance_windows.get((source_room['key'], booking_date), ())
                    for item in [*display_events, *display_bookings]:
                        if (item['elapsed'] or item.get('transferred') or item.get('transfer_group') or item.get('room_transfer_hold')
                                or item.get('status', 'confirmed') != 'confirmed'
                                or any(_minutes(window.start) < item['end_minutes']
                                       and _minutes(window.end) > item['start_minutes'] for window in windows)):
                            continue
                        key = f"booking-{item['id']}" if 'status' in item else exact_transfer_key(item)
                        item['transfer_selection_key'] = f'{booking_date}:{key}'
            grid_row["cells"].append({
                "day": day,
                **day_info,
                "highlighted": (
                    bool(selected_booking and day == DAYS[selected_booking.booking_date.weekday()]
                         and _minutes(selected_booking.from_time) < (hour + 1) * 60
                         and _minutes(selected_booking.to_time) > hour * 60)
                    or bool(preview_periods and day == DAYS[selected_date.weekday()]
                            and any(start < (hour + 1) * 60 and end > hour * 60 for start, end in preview_periods))
                ),
                "maintenance_focused": bool(selected_maintenance and booking_date == selected_maintenance.date
                                            and _minutes(selected_maintenance.start) < (hour+1)*60
                                            and _minutes(selected_maintenance.end) > hour*60),
                "maintenance_focus_start": bool(selected_maintenance and booking_date == selected_maintenance.date
                                                and hour == selected_maintenance.start.hour),
                "events": display_events,
                "bookings": display_bookings,
                "transfer_out": historical_events,
                "transfer_focused": any(item.get('transfer_focused') for item in [*display_events, *display_bookings]),
                "free_rooms": free_rooms,
                "has_held_requests": any(held["weekday"] == day and held["start_minutes"] < (hour+1)*60 and held["end_minutes"] > hour*60 for held in blocking_events),
                "has_pending_holds": any(held['status'] == 'pending' and held['weekday'] == day and held['start_minutes'] < (hour+1)*60 and held['end_minutes'] > hour*60 for held in blocking_events),
                "has_approved_bookings": any(held['status'] in ('hod_approved', 'confirmed') and held['weekday'] == day and held['start_minutes'] < (hour+1)*60 and held['end_minutes'] > hour*60 for held in blocking_events),
                "has_maintenance": bool(maintenance_keys),
                "elapsed": (hour+1)*60 <= elapsed_minutes,
                "maintenance_available": maintenance_available,
                "booking_hours_visible": not selected_maintenance or TIME_START_DEFAULT <= hour < effective_time_end,
                "free_room_indexes_json": json.dumps([
                    room_indexes[room["key"]] for room in free_rooms
                ]),
                "booking_date": booking_date.isoformat(),
            })
        grid_rows.append(grid_row)

    if filters['selected_room_key'] and not (
        transfer_picker or transfer_history_view or transfer_destination or maintenance_picker or revision_popup
    ):
        for day_cells in zip(*(row['cells'] for row in grid_rows)):
            first_cell = previous_event = None
            for cell in day_cells:
                event = cell['events'][0] if (
                    len(cell['events']) == 1 and not cell['bookings'] and not cell['transfer_out']
                    and not cell['is_holiday'] and not cell['has_maintenance'] and not cell['highlighted']
                    and not cell['maintenance_focused'] and not cell['maintenance_available']
                    and not cell['free_rooms']
                ) else None
                if event and not event.get('transferred') and event == previous_event:
                    first_cell['rowspan'] = first_cell.get('rowspan', 1) + 1
                    cell['covered_by_class'] = True
                else:
                    first_cell = cell
                previous_event = event

    first_focused_cell = next((cell for row in grid_rows for cell in row['cells'] if cell['transfer_focused']), None)
    if first_focused_cell:
        first_focused_cell['transfer_focus_start'] = True

    # One message per holiday column; prefer an empty cell so existing cards stay readable.
    for day in visible_days:
        holiday_cells = [cell for row in grid_rows for cell in row['cells'] if cell['day'] == day and cell['is_holiday']]
        empty_cells = [cell for cell in holiday_cells if not cell['events'] and not cell['bookings']
                       and not cell['transfer_out']]
        if empty_cells:
            empty_cells[len(empty_cells)//2]['holiday_message'] = True

    params = request.GET.copy()
    params.pop("export", None)
    params["semester"] = selected_semester
    params["export"] = "csv"
    if include_weekends:
        params["include_weekends"] = "1"
    if include_after_hours:
        params["include_after_hours"] = "1"

    booking_room_catalog_data = [
        {
            "key": room["key"],
            "campus": room["campus"],
            "building": room["building"],
            "room_name": room["room_name"],
            "room_code": room["room_code"],
            "building_key": room["building_key"],
            "capacity": room["capacity"],
            "floor_code":room.get("floor_code",""),
            "category_key": room["category_key"],
        }
        for room in booking_room_catalog
    ]

    from .utilization_summary import summarize_utilization
    from .classroom_selection import playground_sport, selection_context
    summary = None if timetable_popup or revision_popup else summarize_utilization(
        booking_room_catalog,
        [*filters['occupancy_classes'], *[event for event in blocking_events if event['status'] == 'confirmed']],
        selected_days, summary_grid_start, summary_grid_end,
        closures={(room['key'], day) for room in booking_room_catalog for day in selected_days
                  if (day, room['campus']) in closed_days},
    )
    category_summary = []
    idle_rooms = []
    total_classrooms = []
    if summary is not None:
        for item in summary["room_usage"]:
            has_timetable = item["key"] in timetabled_room_keys
            if has_timetable and item["minutes"]:
                continue
            room = room_by_key[item["key"]]
            idle_rooms.append({
                "campus": room["campus"], "building": room["building"],
                "floor": room["floor_code"], "code": room["room_code"],
                "room_type": "Sports Facility" if playground_sport(room)[0] else room["category_label"],
                "reason": "No use this week" if has_timetable else "No timetable",
                "hours_used": item["minutes"] / 60,
            })
        for room in master_room_by_key.values():
            restroom_type = RESTROOM_CATEGORIES.get(room["report_category_key"])
            if not restroom_type:
                continue
            if any(filters[filter_key] and filters[filter_key] != value for filter_key, value in (
                ("selected_campus", room["campus_key"]),
                ("selected_building", room["building_key"]),
                ("selected_floor", room["floor_code"] or "__unrecorded__"),
                ("selected_room_key", room["key"]),
            )):
                continue
            if search and not any(search in value.casefold() for value in (
                room["campus"], room["building"], room["room_code"], room["room_name"], restroom_type,
            )):
                continue
            idle_rooms.append({
                "campus": room["campus"], "building": room["building"],
                "floor": room["floor_code"], "code": room["room_code"],
                "room_type": restroom_type, "reason": "No classroom timetable",
                "hours_used": None,
            })
        idle_rooms.sort(key=lambda room: (room["campus"], room["building"], room["floor"], room["code"]))
        summary["idle"] = len(idle_rooms)
        timetabled_classroom_keys = {
            room["key"] for room in booking_room_catalog
            if room["category_key"] in TOTAL_CLASSROOM_CATEGORIES
            and room["key"] in timetabled_room_keys
        }
        classroom_usage = [
            item for item in summary["room_usage"] if item["key"] in timetabled_classroom_keys
        ]
        classroom_minutes = sum(item["minutes"] for item in classroom_usage)
        classroom_capacity = sum(item["capacity"] for item in classroom_usage)
        summary["rooms"] = len(timetabled_classroom_keys)
        summary["utilization"] = round(classroom_minutes / classroom_capacity * 100, 1) if classroom_capacity else 0
        usage_by_category = defaultdict(list)
        for item in classroom_usage:
            room = room_by_key[item["key"]]
            category = "sports" if playground_sport(room)[0] else room["category_key"]
            usage_by_category[category].append(item)
            total_classrooms.append({
                "campus": room["campus"], "building": room["building"],
                "floor": room["floor_code"], "code": room["room_code"],
                "room_type": "Sports Facility" if category == "sports" else room["category_label"],
                "hours_used": item["minutes"] / 60,
                "percent": round(item["minutes"] / item["capacity"] * 100, 1) if item["capacity"] else None,
            })
        total_classrooms.sort(key=lambda room: (room["campus"], room["building"], room["floor"], room["code"]))
        categories = [(key, label) for key, label, _ in REPORT_CATEGORIES if key in TOTAL_CLASSROOM_CATEGORIES]
        if usage_by_category["sports"]:
            categories.append(("sports", "Sports Facilities"))
        for key, label in categories:
            usage = usage_by_category[key]
            minutes = sum(item["minutes"] for item in usage)
            capacity = sum(item["capacity"] for item in usage)
            category_summary.append({
                "key": key, "label": label, "rooms": len(usage),
                "hours_used": minutes / 60, "hours_available": capacity / 60,
                "percent": round(minutes / capacity * 100, 1) if capacity else None,
            })
        summary["classroom_hours_used"] = classroom_minutes / 60
        summary["classroom_hours_available"] = classroom_capacity / 60
    drawer_utilization = None
    drawer_room_state = ''
    if timetable_popup and filters['selected_room_key'] in room_by_key:
        drawer_room = room_by_key[filters['selected_room_key']]
        drawer_summary = summarize_utilization(
            [drawer_room],
            [*filters['occupancy_classes'], *[event for event in blocking_events if event['status'] == 'confirmed']],
            selected_days, summary_grid_start, summary_grid_end,
            closures={(drawer_room['key'], day) for day in selected_days
                      if (day, drawer_room['campus']) in closed_days},
            include_heatmap=False,
        )
        drawer_usage = drawer_summary['room_usage'][0]
        drawer_utilization = drawer_usage['percent']
        if drawer_usage['capacity'] and not drawer_room['maintenance']:
            if not drawer_usage['minutes']:
                drawer_room_state = 'Available this week'
            elif drawer_usage['minutes'] < drawer_usage['capacity']:
                drawer_room_state = 'Partially booked'
            else:
                drawer_room_state = 'Fully booked'
    headers = _day_headers(visible_days, today=reference_day)
    for header in headers:
        header.update(annotations[header['day']])
    def week_url(day):
        query = request.GET.copy()
        query.pop('booking_id', None)
        query.pop('maintenance_focus', None)
        query.pop('export', None)
        query['date'] = day.isoformat()
        query['semester'] = selected_semester
        return '?' + query.urlencode()

    if timetable_popup:
        back_query = request.GET.copy()
        maintenance_timetable = bool(request.GET.get('maintenance_focus'))
        for key in ('timetable_popup', 'room', 'booking_id', 'maintenance_focus'):
            back_query.pop(key, None)
        if maintenance_timetable:
            back_query.pop('floor', None)
        selection = {'back_to_classrooms_url': '?' + back_query.urlencode()}
    else:
        usage = {item['key']: item for item in summary['room_usage']} if summary is not None else {}
        partially_booked = {key for key, item in usage.items() if 0 < item['minutes'] < item['capacity']}
        fully_booked = {key for key, item in usage.items() if item['capacity'] and item['minutes'] >= item['capacity']}
        selection = selection_context(request, rooms, card_schedules, filters, today,
                                      partially_booked=partially_booked | (rooms_with_open_slots & rooms_with_booked_slots),
                                      fully_booked=fully_booked,
                                      maintenance_windows=maintenance_windows, maintenance_date=reference_day,
                                      grid_hours=(grid_start,grid_end))
        if summary is not None:
            for floor in selection["floor_cards"]:
                for room in floor["classrooms"]:
                    room["weekly_utilization"] = usage.get(room["key"], {}).get('percent')
        if classroom_operator and selection['selection_step'] == 4 and selection['floor_undo_records']:
            selection['floor_undo_token'] = floor_undo_token(
                request.user, filters['selected_campus'], filters['selected_building'],
                filters['selected_floor'], selection['floor_undo_records'],
                [room['key'] for room in selection['classroom_cards']],
            )
    context = {
        **selection,
        "revision_context": revision_context,
        "week_start": week_start, "week_work_end": week_start + timedelta(days=4),
        "previous_week_url": week_url(week_start - timedelta(days=7)),
        "next_week_url": week_url(week_start + timedelta(days=7)),
        "current_week_url": week_url(today),
        "holiday_calendar_available": all(year_available(year) for year in {week_start.year, week_end.year}),
        "design_summary": summary,
        "drawer_utilization": drawer_utilization,
        "drawer_room_state": drawer_room_state,
        "category_summary": category_summary,
        "idle_rooms": idle_rooms,
        "total_classrooms": total_classrooms,
        "report_categories": [{"key": key, "label": label, "color": color} for key, label, color in REPORT_CATEGORIES],
        **filters,
        "grid_rows": grid_rows,
        "visible_days": visible_days,
        "day_headers": headers,
        "maintenance_selection_days": maintenance_selection_days,
        "selected_date": reference_day.isoformat(),
        "selected_period": selected_period,
        "selected_booking": selected_booking,
        "selected_maintenance": selected_maintenance,
        "time_range_label": f"{grid_start:02d}:00-{grid_end:02d}:00",
        "scheduled_hours": round(scheduled_hours, 1),
        "available_rooms": len(available_room_keys),
        "room_count": candidate_rooms,
        "utilization": round(
            scheduled_hours / (candidate_rooms * len(selected_days) * (grid_end - grid_start)) * 100
        ) if candidate_rooms else 0,
        "busiest_day": busiest_day,
        "unmatched_count": sum(not row["room_master_match"] for row in filters["classes"]),
        "show_schedule": render_timetable,
        "maintenance_picker": maintenance_picker,
        "maintenance_room": room_by_key.get(filters['selected_room_key']),
        "maintenance_building_label": next((room['building'] for room in rooms
                                            if room['building_key']==filters['selected_building']), ''),
        "maintenance_reasons": available_reasons() if classroom_operator and not maintenance_picker else [],
        "today_iso": today.isoformat(),
        "transfer_max_date": (today + timedelta(days=366)).isoformat(),
        "booking_room_catalog_json": booking_room_catalog_data,
        "booking_events": booking_events,
        "include_weekends": include_weekends,
        "include_after_hours": include_after_hours,
        "booking_role": booking_role,
        "maintenance_operator": classroom_operator,
        "can_book": not maintenance_picker and not transfer_history_view and not transfer_destination and (
            revision_context is not None or (
                can_request_booking(request.user, booking_role)
                and booking_role in ("HOSPITALITY", "ADMIN", "CAMPUS_ADMIN", "HOD")
            )
        ),
        "is_reviewer": is_reviewer,
        "pending_requests_count": pending_requests_count,
        "export_url": f"?{params.urlencode()}",
        "data_error": " ".join(data_errors),
        "transfer_picker_error": transfer_picker_error,
    }
    context['timetable_popup'] = timetable_popup
    context['transfer_destination_view'] = bool(transfer_destination)
    context['transfer_destination_weeks'] = transfer_destination['weeks'] if transfer_destination else []
    context['transfer_destination_booking_id'] = transfer_destination.get('booking_id') if transfer_destination else ''
    context['transfer_history_query'] = request.GET.get('history_query', '')
    transfer_history_destination_view = bool(transfer_destination and request.GET.get('history_query'))
    context['transfer_history_view'] = transfer_history_view or transfer_history_destination_view
    if transfer_history_view:
        history_url = reverse('room_transfer_history')
        history_query = QueryDict(request.GET.get('history_query', ''))
        entry_id = history_query.get('open', '')
        if re.fullmatch(r'transfer-(?:group|single)-[0-9]+', entry_id):
            history_url += f'?{history_query.urlencode()}'
            if not re.fullmatch(r'[0-9]{1,9}', history_query.get('history_scroll', '')):
                history_url += f'#{entry_id}'
        context['transfer_history_back_url'] = history_url
    elif transfer_history_destination_view:
        history_url = reverse('room_transfer_history')
        history_query = QueryDict(request.GET['history_query'])
        entry_id = history_query.get('open', '')
        if re.fullmatch(r'transfer-(?:group|single)-[0-9]+', entry_id):
            history_url += f'?{history_query.urlencode()}'
            if not re.fullmatch(r'[0-9]{1,9}', history_query.get('history_scroll', '')):
                history_url += f'#{entry_id}'
        context['transfer_history_back_url'] = history_url
    context['transfer_picker'] = transfer_picker
    if classroom_operator and not maintenance_picker and not revision_popup:
        from .running_transfer import REASONS
        context['running_transfer_reasons'] = REASONS
    context['revision_popup'] = revision_popup
    context['timetable_layout'] = 'workspace/timetable_popup.html' if timetable_popup or revision_popup else 'base.html'
    response = render(request, "workspace/class_utilization.html", context)
    if timetable_popup or revision_popup:
        response['X-Frame-Options'] = 'SAMEORIGIN'
    return response
