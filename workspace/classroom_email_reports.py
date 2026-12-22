"""Secure, time-limited Excel reports linked from classroom action emails."""
from datetime import timedelta
import base64
from html import escape
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from django.conf import settings
from django.core import signing
from django.http import Http404, HttpResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from .models import ClassroomEmailReport


REPORT_SALT = 'gsams.classroom-email-report.v1'
REPORT_MAX_AGE = int(timedelta(days=30).total_seconds())
HEADERS = (
    'Campus', 'Original Building', 'Original Floor', 'Original Room Number',
    'Destination Building', 'Destination Floor', 'Destination Room Number',
    'From Date', 'Till Date', 'Capacity', 'Faculty Name', 'Subject Name',
    'Subject Code', 'Class Timings',
)
MAINTENANCE_HEADERS = (
    'Campus', 'Building', 'Floor', 'Date', 'Timing', 'Reasons', 'Till Date', 'HOSPITALITY Name',
)
BOOKING_HEADERS = (
    'Campus', 'Building', 'Floor', 'Room Number', 'Booking Date',
    'Starting Time', 'Ending Time', 'Duration', 'Faculty Name',
    'Employee ID', 'Department', 'Subject Name', 'Subject Code',
    'Purpose', 'Status',
)


def _room_details(key, rooms):
    if not key:
        return {'campus': '', 'building': '', 'floor': '', 'room': '', 'capacity': ''}
    parts = str(key).split('|')
    room = rooms.get(key, {})
    return {
        'campus': room.get('campus') or (parts[0] if parts else ''),
        'building': room.get('building') or room.get('building_code') or (parts[1] if len(parts) > 1 else ''),
        'floor': room.get('floor_code') or '',
        'room': room.get('room_code') or (parts[2] if len(parts) > 2 else ''),
        'capacity': room.get('capacity') if room.get('capacity') is not None else '',
    }


def _report_rows(kind, periods, maintenance_info):
    try:
        from .class_utilization import _load_room_catalog
        rooms = _load_room_catalog()[1]
    except Exception:
        rooms = {}
    if kind == 'maintenance':
        rows = []
        reasons = ', '.join(maintenance_info.get('reasons', []))
        till_date = maintenance_info.get('till_date', '')
        hospitality_name = maintenance_info.get('hospitality_name', '')
        windows = maintenance_info.get('windows', [])
        for room_key in maintenance_info.get('rooms', []):
            room = _room_details(room_key, rooms)
            if windows:
                for window in windows:
                    rows.append([
                        room['campus'], room['building'], room['floor'], window.get('date', ''),
                        f"{window.get('start', '')} - {window.get('end', '')}",
                        reasons, till_date, hospitality_name,
                    ])
            else:
                rows.append([
                    room['campus'], room['building'], room['floor'], maintenance_info.get('from_date', ''),
                    maintenance_info.get('timing', ''), reasons, till_date, hospitality_name,
                ])
        return rows

    rows = []
    for period in periods:
        source_key = period.get('from_room') or period.get('room_key') or ''
        destination_key = period.get('to_room') or ''
        source = _room_details(source_key, rooms)
        destination = _room_details(destination_key, rooms)
        from_date = maintenance_info.get('from_date') or period.get('date', '')
        till_date = maintenance_info.get('till_date') or period.get('new_date') or period.get('date', '')
        if period.get('withdrawn'):
            destination = source
        capacity = destination['capacity'] if destination_key and destination['capacity'] != '' else source['capacity']
        class_times = f"{str(period.get('start', ''))[:5]}–{str(period.get('end', ''))[:5]}"
        if period.get('new_start') or period.get('new_end'):
            new_times = (f"{str(period.get('new_start', period.get('start', '')))[:5]}–"
                         f"{str(period.get('new_end', period.get('end', '')))[:5]}")
            if new_times != class_times:
                class_times += f'; new time {new_times}'
        rows.append([
            source['campus'], source['building'], source['floor'], source['room'],
            destination['building'], destination['floor'], destination['room'],
            from_date, till_date, capacity, period.get('faculty', ''),
            period.get('subject', ''), period.get('subject_code', ''), class_times,
        ])
    return rows


def create_report_link(kind, periods, *, maintenance_info=None):
    payload = {
        'kind': kind,
        'headers': list(MAINTENANCE_HEADERS if kind == 'maintenance' else HEADERS),
        'rows': _report_rows(kind, periods, maintenance_info or {}),
    }
    report = ClassroomEmailReport.objects.create(notification_type=kind, payload=payload)
    signed_id = signing.TimestampSigner(salt=REPORT_SALT).sign(str(report.pk))
    url_token = base64.urlsafe_b64encode(signed_id.encode('ascii')).decode('ascii').rstrip('=')
    return settings.CLASSROOM_PUBLIC_BASE_URL.rstrip('/') + reverse(
        'classroom_email_report', kwargs={'token': url_token},
    )


def booking_report_row(booking, floor='', status=''):
    booking_date = booking.booking_date
    date_text = booking_date.isoformat() if hasattr(booking_date, 'isoformat') else str(booking_date or '')
    from_time = booking.from_time
    start_text = from_time.strftime('%I:%M %p') if hasattr(from_time, 'strftime') else str(from_time or '')
    to_time = booking.to_time
    end_text = to_time.strftime('%I:%M %p') if hasattr(to_time, 'strftime') else str(to_time or '')
    return [
        booking.campus_code or booking.requester_campus or '',
        booking.building_name or '',
        floor or '',
        booking.room_code or '',
        date_text,
        start_text,
        end_text,
        f'{booking.duration_hours} hour(s)',
        booking.teacher_name or booking.booked_by.get_full_name() or booking.booked_by.username,
        booking.teacher_id or booking.booked_by.emp_id or booking.booked_by.username,
        booking.requester_department or booking.booked_by.dept_code or '',
        booking.subject_name or booking.title or '',
        booking.subject_code or '',
        booking.purpose or '',
        status or booking.status,
    ]


def create_booking_report_link(booking, floor='', status=''):
    payload = {
        'kind': 'booking',
        'headers': list(BOOKING_HEADERS),
        'rows': [booking_report_row(booking, floor=floor, status=status)],
    }
    report = ClassroomEmailReport.objects.create(notification_type='booking', payload=payload)
    signed_id = signing.TimestampSigner(salt=REPORT_SALT).sign(str(report.pk))
    url_token = base64.urlsafe_b64encode(signed_id.encode('ascii')).decode('ascii').rstrip('=')
    return settings.CLASSROOM_PUBLIC_BASE_URL.rstrip('/') + reverse(
        'classroom_email_report', kwargs={'token': url_token},
    )


def booking_workbook(booking, floor='', status=''):
    return _workbook(
        [booking_report_row(booking, floor=floor, status=status)],
        headers=BOOKING_HEADERS,
        sheet_name='Booking Details',
    )


def _column_name(number):
    name = ''
    while number:
        number, remainder = divmod(number - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _workbook(rows, headers=HEADERS, sheet_name='Classroom Actions'):
    sheet_ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    package_ns = 'http://schemas.openxmlformats.org/package/2006'
    relationships = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as workbook:
        workbook.writestr('[Content_Types].xml', f'<Types xmlns="{package_ns}/content-types">'
                           '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                           '<Default Extension="xml" ContentType="application/xml"/>'
                           '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                           '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                           '</Types>')
        workbook.writestr('_rels/.rels', f'<Relationships xmlns="{package_ns}/relationships">'
                           f'<Relationship Id="rId1" Type="{relationships}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        workbook.writestr('xl/workbook.xml', f'<workbook xmlns="{sheet_ns}" xmlns:r="{relationships}">'
                           f'<sheets><sheet name="{escape(sheet_name, quote=True)}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        workbook.writestr('xl/_rels/workbook.xml.rels', f'<Relationships xmlns="{package_ns}/relationships">'
                           f'<Relationship Id="rId1" Type="{relationships}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        all_rows = [headers, *rows]
        with workbook.open('xl/worksheets/sheet1.xml', 'w') as sheet:
            sheet.write(f'<worksheet xmlns="{sheet_ns}"><sheetData>'.encode())
            for row_number, row in enumerate(all_rows, 1):
                cells = []
                for column_number, value in enumerate(row, 1):
                    cell = f'{_column_name(column_number)}{row_number}'
                    text = escape(str(value if value is not None else ''), quote=False)
                    cells.append(f'<c r="{cell}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
                sheet.write((f'<row r="{row_number}">' + ''.join(cells) + '</row>').encode('utf-8'))
            sheet.write(b'</sheetData></worksheet>')
    return output.getvalue()


@require_GET
def download(request, token):
    try:
        padding = '=' * (-len(token) % 4)
        signed_id = base64.urlsafe_b64decode(token + padding).decode('ascii')
        report_id = signing.TimestampSigner(salt=REPORT_SALT).unsign(
            signed_id, max_age=REPORT_MAX_AGE,
        )
        report = ClassroomEmailReport.objects.get(pk=report_id)
    except (signing.BadSignature, signing.SignatureExpired, ValueError, TypeError,
            UnicodeDecodeError, ClassroomEmailReport.DoesNotExist):
        raise Http404('This classroom report link is invalid or has expired.')
    payload = report.payload
    kind = payload.get('kind')
    if kind not in ('booking', 'transfer', 'transfer_withdrawal', 'maintenance') or not isinstance(payload.get('rows'), list):
        raise Http404('This classroom report is unavailable.')
    if kind == 'booking':
        response = HttpResponse(
            _workbook(payload['rows'], BOOKING_HEADERS, 'Booking Details'),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="classroom-booking-details.xlsx"'
        response['Cache-Control'] = 'private, no-store'
        return response
    response = HttpResponse(
        _workbook(
            payload['rows'], payload.get('headers', list(MAINTENANCE_HEADERS if kind == 'maintenance' else HEADERS)),
            'Maintenance' if kind == 'maintenance' else 'Transfers',
        ),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    filename = 'classroom-maintenance-details.xlsx' if kind == 'maintenance' else 'classroom-transfer-details.xlsx'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    return response
