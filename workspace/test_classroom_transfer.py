import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from html import unescape
import re
from threading import Barrier
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth.models import Group
from django.core import mail
from django.db import DatabaseError, connections, transaction
from django.template.loader import render_to_string
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from usermanagement.models import User, UserGroups

from . import class_utilization as cu
from .booking_workflow import slot
from .models import (
    ClassroomBooking, ClassroomBookingLock, ClassroomMaintenance, ClassroomMaintenanceRoom,
    ClassroomMaintenanceWindow, ClassroomTransfer, ClassroomTransferRequest, RoomMaster, TimeTableMaster,
)


class ClassroomTransferTests(TransactionTestCase):
    databases = {'default', 'GITAM'}
    day = date(2031, 2, 10)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connections['GITAM'].schema_editor() as editor:
            editor.create_model(RoomMaster)
            editor.create_model(TimeTableMaster)

    @classmethod
    def tearDownClass(cls):
        with connections['GITAM'].schema_editor() as editor:
            editor.delete_model(TimeTableMaster)
            editor.delete_model(RoomMaster)
        super().tearDownClass()

    def setUp(self):
        self.addCleanup(RoomMaster.objects.using('GITAM').all().delete)
        self.addCleanup(TimeTableMaster.objects.using('GITAM').all().delete)
        clock = patch('workspace.classroom_transfer.local_now', return_value=datetime.combine(self.day, time(8)))
        clock.start()
        self.addCleanup(clock.stop)
        request_clock = patch('workspace.classroom_transfer_requests.local_now', return_value=datetime.combine(self.day, time(8)))
        request_clock.start()
        self.addCleanup(request_clock.stop)
        ClassroomBookingLock.objects.get_or_create(pk=1)
        self.admin = self.make_user('ADMIN')
        self.hospitality = self.make_user('HOSPITALITY')
        self.faculty = self.make_user('STAFF')
        self.term = cu.get_current_semester(self.day)
        for pk, campus, building, code, status in (
            (1, 'VSP', 'ICT', '101', 'A'), (2, 'VSP', 'LIB', '201', 'A'),
            (3, 'VSP', 'LIB', '202', 'M'), (4, 'VSP', 'LIB', '203', 'A'),
            (5, 'BLR', 'MAIN', '101', 'A'),
        ):
            RoomMaster.objects.using('GITAM').create(
                pk=pk, campus_code=campus, room_code=code, building_code=building,
                building_name=building, floor_code='1', current_status=status,
                room_category='Class Room', is_active=True,
            )
        for pk, room, building, instructor, subject in (
            (1, '101', 'ICT', self.faculty.emp_id, 'Networks'),
            (2, '203', 'LIB', 'OTHER', 'Physics'),
            (3, '101', 'ICT', self.faculty.emp_id, 'Networks'),
        ):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday='Monday', from_time=time(10), to_time=time(11),
                room_number=room, building_name=building, empid=instructor, empname=instructor,
                section='B' if pk == 3 else 'A',
                subject_name=subject, subject_code='CS101' if subject == 'Networks' else 'PH101',
                sem_flag=self.term, status_flag='A',
            )

    def make_user(self, group):
        user = User.objects.create_user(
            username=group.lower(), first_name=group.title(), campus='VSP',
            email=f'{group.lower()}@example.com', emp_id=group + '01', phone=12345,
        )
        team, _ = Group.objects.get_or_create(name=group)
        UserGroups.objects.create(user=user, group=team, role=group, is_active=True)
        return user

    def timetable(self, day, **params):
        return self.client.get(reverse('classroom_transfer_timetable'), {
            'empid': self.faculty.emp_id, 'week': day.isoformat(), **params,
        })

    def select_occurrence(self):
        result = self.timetable(self.day).json()
        self.assertEqual(result['faculty']['phone'], '12345')
        self.assertEqual(result['faculty']['email'], self.faculty.email)
        self.assertEqual([item['label'] for item in result['subjects']], ['Networks | CS101'])
        subject = result['subjects'][0]['value']
        timetable = self.timetable(self.day, subject=subject).json()['timetable']
        self.assertNotIn('Physics', timetable)
        self.assertIn('08:00 AM', timetable)
        self.assertIn('04:00 PM', timetable)
        self.assertNotIn('Saturday', timetable)
        self.assertNotIn('Room 101', timetable)
        self.assertIn('class="ct-slot-subject">Networks</span>', timetable)
        self.assertIn('class="ct-slot-code">CS101</span>', timetable)
        tokens = re.findall(r'data-transfer-class="([^"]+)"', timetable)
        self.assertEqual(len(tokens), 1)
        return subject, unescape(tokens[0])

    def submit(self, token, room='VSP|LIB|201', purpose='Maintenance'):
        return self.client.post(reverse('classroom_transfer_occurrence'), {
            'class': token, 'room': room, 'purpose': purpose,
        }, content_type='application/json')

    def test_transfer_moves_only_one_occurrence_and_releases_the_original_room(self):
        self.client.force_login(self.hospitality)
        self.assertContains(self.client.get(reverse('scheduled_classroom_transfer')), 'Transfer History')
        subject, token = self.select_occurrence()
        details = self.client.get(reverse('classroom_transfer_occurrence'), {'class': token}).json()
        self.assertEqual({room['key']: room['state'] for room in details['rooms']}, {
            'VSP|ICT|101': 'Original classroom', 'VSP|LIB|201': 'Available',
            'VSP|LIB|202': 'Under maintenance', 'VSP|LIB|203': 'Occupied',
        })
        self.assertEqual(self.submit(token, room='VSP|LIB|202').status_code, 400)
        self.assertEqual(self.submit(token, room='BLR|MAIN|101').status_code, 400)
        self.assertEqual(self.submit(token, purpose=' ').status_code, 400)
        self.assertEqual(self.submit(token).status_code, 200)
        self.assertEqual(self.submit(token).status_code, 400)
        transfer = ClassroomTransfer.objects.get()
        self.assertEqual((transfer.class_date, transfer.from_time, transfer.to_time), (self.day, time(10), time(11)))
        self.assertEqual(transfer.transferred_by, self.hospitality)
        self.assertContains(self.client.get(reverse('scheduled_classroom_transfer')), 'Maintenance')
        self.assertEqual(TimeTableMaster.objects.using('GITAM').get(pk=1).room_number, '101')
        timetable = self.timetable(self.day, subject=subject).json()['timetable']
        self.assertNotIn('data-transfer-class', timetable)
        self.assertIn('data-transfer-class',
                      self.timetable(self.day + timedelta(days=7), subject=subject).json()['timetable'])
        for room_key in (transfer.original_room_key, transfer.destination_room_key):
            url = reverse('class_utilization') + '?' + urlencode({
                'room': room_key, 'date': self.day.isoformat(), 'timetable_popup': '1',
            })
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            detail = reverse('room_transfer_details', args=('occurrence', transfer.pk))
            self.assertContains(response, f'data-transfer-details="{detail}"', count=1)
            self.assertContains(response, 'data-subject-code="CS101"', count=1)
            if room_key == transfer.original_room_key:
                self.assertContains(response, 'cu-transfer-out')
                timetable_row = next(row for row in response.context['grid_rows']
                                     if row['start_time'] == '10:00' and row['end_time'] == '11:00')
                cell = next(cell for cell in timetable_row['cells'] if cell['day'] == 'Monday')
                self.assertTrue(cell['free_rooms'])
                self.assertEqual(len(cell['transfer_out']), 1)
                row_pattern = (
                    r'<tr>\s*<th scope="row"[^>]*>(?:(?!</th>).)*?'
                    rf'<span class="cu-time-hr">{re.escape(timetable_row["start_time"])}</span>\s*'
                    r'<span class="cu-time-sep">to</span>\s*'
                    rf'<span class="cu-time-hr">{re.escape(timetable_row["end_time"])}</span>.*?'
                    r'</th>(.*?)</tr>'
                )
                row_markup = re.search(row_pattern, response.content.decode(), re.S)
                self.assertIsNotNone(row_markup, 'Could not locate the exact timetable row.')
                original_cell_markup = row_markup.group(1).split('</td>', 1)[0]
                self.assertNotIn('cu-slot-available', original_cell_markup)
            else:
                self.assertContains(response, 'data-status="Transferred"')
                self.assertNotContains(response, 'cu-transfer-out')

        data = {'booking_date': self.day.isoformat(), 'from_time': '10:00', 'to_time': '11:00'}
        slot({**data, 'room_key': transfer.original_room_key})
        with self.assertRaisesMessage(ValueError, 'A scheduled class occupies'):
            slot({**data, 'room_key': transfer.destination_room_key})
        ClassroomBooking.objects.create(
            booked_by=self.faculty, campus_code='VSP', building_name='ICT', room_code='101',
            room_key=transfer.original_room_key, semester_flag=self.term, booking_date=self.day,
            from_time=time(10), to_time=time(11), status='confirmed', title='Replacement class',
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse('class_utilization'), {
            'room': transfer.original_room_key, 'date': self.day.isoformat(), 'timetable_popup': '1',
        })
        cell = next(cell for row in response.context['grid_rows'] if row['start_time'] == '10:00'
                    for cell in row['cells'] if cell['day'] == 'Monday')
        self.assertEqual(len(cell['transfer_out']), 1)
        self.assertEqual([booking['title'] for booking in cell['bookings']], ['Replacement class'])
        self.assertFalse(cell['free_rooms'])

    def test_selection_flows_and_atomic_destination_recheck(self):
        self.client.force_login(self.hospitality)
        endpoint = reverse('running_classroom_transfer') + '?selection=1'
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3, 4, 5)).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').filter(pk=3).update(from_time=time(11), to_time=time(12))
        now = datetime.combine(self.day, time(9))
        booking = ClassroomBooking.objects.create(
            booked_by=self.faculty, campus_code='VSP', building_name='ICT', room_code='101',
            room_key='VSP|ICT|101', semester_flag=self.term, booking_date=self.day,
            from_time=time(12), to_time=time(13), status='confirmed', title='Extra class',
        )
        ClassroomBooking.objects.create(
            booked_by=self.faculty, campus_code='VSP', building_name='ICT', room_code='101',
            room_key='VSP|ICT|101', semester_flag=self.term, booking_date=self.day,
            from_time=time(8), to_time=time(9), status='confirmed', title='Completed class',
        )

        def submit(action, **values):
            return self.client.post(endpoint, {
                'action': action, 'from_room': 'VSP|ICT|101', 'flow': 'single',
                'start_date': self.day.isoformat(), **values,
            }, content_type='application/json')

        next_monday = (self.day + timedelta(days=7)).isoformat()
        with patch('workspace.running_transfer.local_now', return_value=now):
            for flow, params, expected in (
                ('single', {}, 3), ('periods', {}, 3), ('day', {}, 3),
                ('days', {'dates': [self.day.isoformat(), next_monday]}, 5),
                ('week', {'week': '0'}, 3), ('week', {'week': '1'}, 2),
                ('range', {'end_date': next_monday}, 5),
            ):
                with self.subTest(flow=flow, params=params):
                    response = submit('periods', flow=flow, **params)
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual(len(response.json()['periods']), expected)
            periods = submit('periods').json()['periods']
            selected = [item['key'] for item in periods]
            self.assertIn(f'{self.day}:booking-{booking.pk}', selected)
            timetable_url = reverse('class_utilization') + '?' + urlencode({
                'room': 'VSP|ICT|101', 'date': self.day.isoformat(), 'timetable_popup': '1',
            })
            with patch('workspace.class_utilization.timezone', wraps=cu.timezone) as timetable_clock:
                timetable_clock.now.return_value = now
                normal = self.client.get(timetable_url)
                picker = self.client.get(timetable_url + '&transfer=running')
            self.assertNotContains(normal, 'data-rt-period=')
            self.assertContains(picker, 'data-rt-timetable')
            self.assertContains(picker, 'data-rt-period=', count=3)
            self.assertContains(picker, 'data-rt-day=')
            self.assertNotContains(picker, 'name="from_room"')
            self.assertNotContains(picker, 'name="flow"')
            self.assertEqual(submit('preview', selected=selected).status_code, 400)
            response = submit('preview', flow='periods', selected=selected)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual({room['key'] for room in response.json()['rooms']}, {'VSP|LIB|201'})
            picks = [{'key': key, 'room': 'VSP|ICT|101'} for key in selected]
            payload = {'flow': 'timetable', 'selected': picks, 'room': 'VSP|LIB|201',
                       'reason': 'Faculty request', 'student_count': 30}
            response = submit('save', **payload)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(submit('save', **payload).status_code, 400)
        booking.refresh_from_db()
        self.assertEqual(booking.room_key, 'VSP|LIB|201')
        self.assertEqual(ClassroomTransfer.objects.count(), 2)
        group = ClassroomTransferRequest.objects.get(transfer_type='immediate')
        history = reverse('room_transfer_history')
        withdraw = reverse('withdraw_room_transfer', args=('group', group.pk))
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            page = self.client.get(history)
            self.assertContains(page, '<strong>3 periods</strong>', count=1)
            self.assertContains(page, 'data-withdraw-transfer=', count=4)
            self.assertContains(page, 'Withdraw all 3 periods')
            self.assertContains(page, 'data-status="active"')
            self.assertNotContains(page, '<del>')
            self.assertContains(page, '/classroom_transfer/destination/', count=3)
            filtered_history = self.client.get(history, {'q': 'Networks', 'page': 1})
            entry = filtered_history.context['records'][0]
            viewed = self.client.get(entry['sessions'][0]['view'])
            self.assertEqual(viewed.context['selected_room_key'], 'VSP|LIB|201')
            self.assertContains(viewed, 'Transferred')
            self.assertContains(viewed, 'cu-transfer-focused')
            self.assertContains(viewed, 'Campus <strong>VSP</strong>')
            self.assertContains(viewed, 'Building <strong>LIB</strong>')
            self.assertContains(viewed, 'Floor <strong>1</strong>')
            self.assertContains(viewed, 'Room <strong>201</strong>')
            back = viewed.context['transfer_history_back_url']
            self.assertIn('q=Networks&page=1', back)
            self.assertTrue(back.endswith('#' + entry['id']))
            restored_history = self.client.get(back.split('#')[0])
            self.assertContains(restored_history, f'id="{entry["id"]}" open')
            scroll_query = urlencode({'open': entry['id'], 'history_scroll': 628, 'q': 'Networks', 'page': 1})
            viewed_at_scroll = self.client.get(entry['sessions'][0]['view'] + '&' + urlencode({'history_query': scroll_query}))
            scroll_back = viewed_at_scroll.context['transfer_history_back_url']
            self.assertIn('history_scroll=628', scroll_back)
            self.assertNotIn('#', scroll_back)
            self.assertContains(self.client.get(scroll_back), f'id="{entry["id"]}" open')
            for day_offset, timing, weekends, extended in (
                (0, '10:00-11:00', False, False),
                (0, '16:00-17:00', False, True),
                (5, '10:00-11:00', True, False),
                (6, '16:00-17:00', True, True),
            ):
                with self.subTest(day_offset=day_offset, timing=timing):
                    view = self.client.get(reverse('class_utilization'), {
                        'room': 'VSP|LIB|201', 'date': (self.day + timedelta(days=day_offset)).isoformat(),
                        'timetable_popup': '1', 'transfer_history': '1', 'transfer_preview': timing,
                    })
                    self.assertContains(view, 'Back to Transfer History')
                    for action in ('Download Excel', 'Back to Classrooms', 'Transfer Class', 'Set Maintenance'):
                        self.assertNotContains(view, action)
                    self.assertEqual(view.context['include_weekends'], weekends)
                    self.assertEqual(view.context['include_after_hours'], extended)
                    self.assertFalse(view.context['can_book'])
            conflict = ClassroomBooking.objects.create(
                booked_by=self.faculty, campus_code='VSP', building_name='ICT', room_code='101',
                room_key='VSP|ICT|101', semester_flag=self.term, booking_date=self.day,
                from_time=time(10), to_time=time(11), status='confirmed', title='Conflict',
            )
            self.assertContains(self.client.post(withdraw), 'Overlapping classroom booking: Conflict', status_code=400)
            self.assertEqual(ClassroomTransfer.objects.count(), 2)
            conflict.status = 'cancelled'
            conflict.save(update_fields=['status'])
            response = self.client.post(withdraw)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.post(withdraw).status_code, 400)
            withdrawn = self.client.get(history)
            self.assertContains(withdrawn, '<strong>3 periods</strong>', count=1)
            self.assertContains(withdrawn, 'Restored to original room', count=3)
            self.assertContains(withdrawn, 'data-status="withdrawn"')
            self.assertNotContains(withdrawn, 'data-withdraw-transfer=')
        booking.refresh_from_db()
        group.refresh_from_db()
        self.assertEqual(booking.room_key, 'VSP|ICT|101')
        self.assertEqual(group.status, 'cancelled')
        self.assertEqual(ClassroomTransfer.objects.filter(withdrawn_by=self.hospitality).count(), 2)
        self.assertFalse(ClassroomTransfer.objects.active().exists())

    def test_individual_withdrawal_restores_shared_period_without_changing_other_dates(self):
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        now = datetime.combine(self.day, time(8))
        next_week = self.day + timedelta(days=7)
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        for pk, start in ((4, 9), (5, 12)):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday='Monday', from_time=time(start), to_time=time(start + 1),
                room_number='101', building_name='ICT', empid=self.faculty.emp_id, empname='Faculty Example',
                section='A', subject_name=f'Networks {start}', subject_code=f'CS{start}',
                sem_flag=self.term, status_flag='A',
            )
        TimeTableMaster.objects.using('GITAM').create(
            pk=6, campus_code='VSP', weekday='Monday', from_time=time(14), to_time=time(15),
            room_number='201', building_name='LIB', empid='OTHER', empname='Other Faculty',
            section='A', subject_name='Other Class', subject_code='OTHER',
            sem_flag=self.term, status_flag='A',
        )
        master = TimeTableMaster.objects.using('GITAM').order_by('pk')
        original = list(master.values())
        _, rooms, aliases = cu._load_room_catalog()
        base_rows = cu._load_timetable(self.term, rooms, aliases, room_key=source)
        chosen_ids = {row['id']: cu.exact_transfer_key(row) for row in base_rows}
        picks = [{'room': source, 'key': f'{day}:{chosen_ids[pk]}'}
                 for day, pk in ((self.day, 4), (self.day, 1), (self.day, 5), (next_week, 1))]
        self.client.force_login(self.hospitality)
        endpoint = reverse('running_classroom_transfer') + '?selection=1'
        with patch('workspace.running_transfer.local_now', return_value=now):
            response = self.client.post(endpoint, {
                'action': 'save', 'flow': 'timetable', 'selected': picks, 'room': destination,
                'reason': 'Exam scheduling', 'remarks': 'Shared lecture', 'student_count': 30,
            }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        group = ClassroomTransferRequest.objects.get(transfer_type='immediate')
        transfer = group.occurrences.get(master_timetable_id=1, class_date=self.day)
        detail = reverse('room_transfer_details', args=('occurrence', transfer.pk))
        withdraw = reverse('withdraw_room_transfer', args=('occurrence', transfer.pk))

        def visible_rows(room, day):
            return cu._load_timetable(self.term, rooms, aliases, room_key=room, week_start=day)

        self.assertFalse(any(row['subject_code'] == 'CS101' for row in visible_rows(source, self.day)))
        original_url = reverse('class_utilization') + '?' + urlencode({
            'room': source, 'date': self.day.isoformat(), 'timetable_popup': '1',
        })
        original_timetable = self.client.get(original_url)
        self.assertContains(original_timetable, f'data-transfer-details="{detail}"', count=1)
        self.assertContains(original_timetable, 'cu-transfer-out', count=3)
        timetable_url = reverse('class_utilization') + '?' + urlencode({
            'room': destination, 'date': self.day.isoformat(), 'timetable_popup': '1',
        })
        timetable = self.client.get(timetable_url)
        self.assertContains(timetable, f'data-transfer-details="{detail}"', count=1)
        self.assertContains(timetable, 'Transferred Class')
        self.assertContains(timetable, 'cu-transferred-slot')
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            popup = self.client.get(detail)
            for label in ('Networks', self.faculty.emp_id, 'A, B', 'Room 101', 'Room 201',
                          'Exam scheduling', 'Shared lecture', self.hospitality.email, 'Withdraw Transfer'):
                self.assertContains(popup, label)
            self.assertContains(popup, 'Affected dates')
            self.assertContains(popup, '10 Feb 2031 &ndash; 17 Feb 2031')
            self.assertContains(popup, '4 periods across 2 days')
            self.assertContains(popup, 'Mon, 10 Feb 2031 &middot; 10:00 AM &ndash; 11:00 AM')
            self.assertNotContains(popup, 'Selected class')
            timetable_view = reverse('room_transfer_destination_timetable', args=('occurrence', transfer.pk))
            self.assertContains(popup, 'title="View transferred timetable"')
            self.assertContains(popup, f'data-transfer-timetable="{timetable_view}"')
            destination_view = self.client.get(timetable_view)
            self.assertEqual(destination_view.status_code, 200)
            self.assertEqual(destination_view.context['selected_room_key'], destination)
            self.assertFalse(destination_view.context['can_book'])
            focused = [cell for row in destination_view.context['grid_rows'] for cell in row['cells']
                       if cell.get('transfer_focused')]
            self.assertEqual([(cell['day'], cell['booking_date']) for cell in focused],
                             [('Monday', self.day.isoformat())] * 3)
            weeks = destination_view.context['transfer_destination_weeks']
            self.assertEqual(len(weeks), 2)
            self.assertContains(destination_view, 'cu-transfer-focused', count=3)
            self.assertNotContains(destination_view, 'data-transfer-details="')
            self.assertRegex(destination_view.content.decode(), r'<button[^>]+cu-transfer-focused[^>]+\bdisabled\b')
            other_cell = next(cell for row in destination_view.context['grid_rows'] if row['start_time'] == '14:00'
                              for cell in row['cells'] if cell['day'] == 'Monday')
            self.assertEqual(other_cell['events'][0]['subject_code'], 'OTHER')
            self.assertFalse(other_cell['transfer_focused'])
            with patch('workspace.class_utilization.timezone', wraps=cu.timezone) as clock:
                clock.now.return_value = datetime.combine(self.day + timedelta(days=30), time(12))
                past_view = self.client.get(timetable_view)
            for classes in re.findall(r'class="([^"]*cu-transfer-focused[^"]*)"', past_view.content.decode()):
                self.assertNotIn('cu-slot-passed', classes)
            next_view = self.client.get(weeks[1]['url'])
            self.assertEqual(next_view.context['week_start'], next_week)
            self.assertEqual(sum(bool(cell.get('transfer_focused'))
                                 for row in next_view.context['grid_rows'] for cell in row['cells']), 1)
            self.assertEqual(self.client.get(timetable_view, {'week': '2031-03-03'}).status_code, 404)
            self.client.force_login(self.faculty)
            self.assertNotContains(self.client.get(detail), 'Withdraw Transfer')
            self.assertEqual(self.client.post(withdraw).status_code, 403)
            self.client.force_login(self.hospitality)
            response = self.client.post(withdraw)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.post(withdraw).status_code, 400)
            history = self.client.get(reverse('room_transfer_history'))
            self.assertContains(history, '3 active')
            self.assertContains(history, 'data-status="partly-active"')
            self.assertContains(history, 'Withdraw all 3 periods')
        transfer.refresh_from_db()
        self.assertEqual(transfer.withdrawn_by, self.hospitality)
        self.assertEqual(group.occurrences.count(), 4)
        self.assertEqual(group.occurrences.active().count(), 3)
        self.assertEqual({row['id'] for row in visible_rows(source, self.day)}, {1, 3})
        self.assertContains(self.client.get(original_url), 'data-subject-code="CS101"', count=1)
        self.assertNotContains(self.client.get(original_url), f'data-transfer-details="{detail}"')
        self.assertFalse(any(row['subject_code'] == 'CS101' for row in visible_rows(destination, self.day)))
        self.assertEqual([row['start_time'] for row in visible_rows(destination, self.day)], ['09:00', '12:00', '14:00'])
        self.assertTrue(any(row['subject_code'] == 'CS101' for row in visible_rows(destination, next_week)))
        self.assertNotContains(self.client.get(timetable_url), f'data-transfer-details="{detail}"')
        self.assertNotContains(self.client.get(detail), 'data-transfer-timetable=')
        self.assertEqual(self.client.get(timetable_view).status_code, 404)
        self.assertEqual(list(master.values()), original)

    def test_transfer_and_withdrawal_update_building_tiles_drawer_and_weekly_totals(self):
        from .booking_analytics import build_analytics

        self.client.force_login(self.hospitality)
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        now = datetime.combine(self.day, time(8))
        url = reverse('class_utilization')
        _, rooms, aliases = cu._load_room_catalog()
        row = cu._load_timetable(self.term, rooms, aliases, room_key=source)[0]
        picks = [{'room': source, 'key': f'{self.day}:{cu.exact_transfer_key(row)}'}]

        def metrics(key):
            params = {'campus': 'VSP', 'building': rooms[key]['building_key'], 'date': self.day.isoformat()}
            building = self.client.get(url, params)
            card = next(room for floor in building.context['floor_cards'] for room in floor['classrooms']
                        if room['key'] == key)
            drawer = self.client.get(url, {**params, 'room': key, 'timetable_popup': '1'})
            snapshot = build_analytics({'start': self.day.isoformat(), 'end': (self.day + timedelta(days=4)).isoformat(),
                                        'room': key}, snapshot=True)
            minutes = snapshot['utilization_summary']['room_usage'][0]['minutes']
            self.assertEqual(card['weekly_utilization'], drawer.context['drawer_utilization'])
            return card['state'], card['weekly_utilization'], minutes

        version_url = reverse('booking_updates')
        before = self.client.get(version_url).json()['version']
        self.assertEqual(metrics(source), ('partial', 2, 60))
        self.assertEqual(metrics(destination), ('available', 0, 0))
        with patch('workspace.running_transfer.local_now', return_value=now):
            result = self.client.post(reverse('running_classroom_transfer') + '?selection=1', {
                'action': 'save', 'flow': 'timetable', 'selected': picks,
                'room': destination, 'reason': 'Exam scheduling', 'student_count': 30,
            }, content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        moved = self.client.get(version_url).json()['version']
        self.assertNotEqual(moved, before)
        self.assertEqual(metrics(source), ('available', 0, 0))
        self.assertEqual(metrics(destination), ('partial', 2, 60))
        transfer = ClassroomTransfer.objects.get()
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            self.assertEqual(self.client.post(reverse('withdraw_room_transfer', args=('occurrence', transfer.pk))).status_code, 200)
        self.assertNotEqual(self.client.get(version_url).json()['version'], moved)
        self.assertEqual(metrics(source), ('partial', 2, 60))
        self.assertEqual(metrics(destination), ('available', 0, 0))

    def test_reference_range_matches_exact_faculty_section_and_time(self):
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        next_monday = self.day + timedelta(days=7)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 4)).update(capacity=60)
        for pk, weekday, faculty, section, hour in (
            (6, 'Tuesday', self.faculty.emp_id, 'A', 10),
            (7, 'Wednesday', 'OTHER', 'A', 10),
            (8, 'Thursday', self.faculty.emp_id, 'B', 10),
            (9, 'Friday', self.faculty.emp_id, 'A', 11),
        ):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday=weekday, from_time=time(hour), to_time=time(hour + 1),
                room_number='101', building_name='ICT', empid=faculty, empname=faculty, section=section,
                subject_name='Networks', subject_code='CS101', sem_flag=self.term, status_flag='A',
            )
        self.client.force_login(self.hospitality)
        url = reverse('running_classroom_transfer') + '?selection=1'

        def post(action, **params):
            response = self.client.post(url, {'action': action, 'flow': 'timetable', 'from_room': source, **params},
                                        content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(8))):
            faculty = post('faculty_periods', faculty=self.faculty.emp_id, week_start=self.day.isoformat())
            self.assertNotIn('OTHER', {item['employee_id'] for item in faculty['periods']})
            reference = next(item for item in faculty['periods']
                             if item['date'] == (self.day + timedelta(days=1)).isoformat())
            dates = {'start_date': self.day.isoformat(), 'end_date': next_monday.isoformat()}
            result = post('range_periods', reference=reference['key'], **dates)
            self.assertEqual([item['date'] for item in result['periods']], [
                self.day.isoformat(), (self.day + timedelta(days=1)).isoformat(), next_monday.isoformat(),
            ])
            self.assertEqual(result['missing_dates'], [
                (self.day + timedelta(days=offset)).isoformat() for offset in range(2, 7)
            ])
            selected = [{key: item[key] for key in ('key', 'room')} for item in result['periods']]
            preview = post('preview', selected=selected)
            self.assertTrue(any('Physics' in slot and 'OTHER' in slot
                                for conflict in preview['conflicts'] for slot in conflict['periods']))
            schedule = post('destination_schedule', selected=selected, room=destination)
            self.assertEqual(len(schedule['days']), 3)
            self.assertTrue(all(any(entry['status'] == 'Selected Transfer'
                                    for slot in day['slots'] for entry in slot['entries'])
                                for day in schedule['days']))
            result = post('save', selected=selected, room=destination, reason='Faculty request', student_count=30)
        self.assertEqual((result['period_count'], result['date_count'], result['actor_role']), (3, 3, 'HOSPITALITY'))
        self.assertEqual(list(ClassroomTransfer.objects.active().order_by('class_date')
                              .values_list('student_count', flat=True)), [30, 30, 30])

    def test_split_destinations_validate_each_week_and_withdraw_independently(self):
        source, first_room, second_room = 'VSP|ICT|101', 'VSP|LIB|201', 'VSP|LIB|203'
        later = self.day + timedelta(days=7)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 4)).update(capacity=60)
        RoomMaster.objects.using('GITAM').filter(pk=2).update(floor_code='8')
        RoomMaster.objects.using('GITAM').filter(pk=3).update(floor_code='9')
        TimeTableMaster.objects.using('GITAM').filter(pk=2).update(from_time=time(12), to_time=time(13))
        conflict = ClassroomBooking.objects.create(
            booked_by=self.admin, campus_code='VSP', building_name='LIB', room_code='201',
            room_key=first_room, semester_flag=self.term, booking_date=later,
            from_time=time(10), to_time=time(11), status='confirmed', title='Later conflict',
        )
        self.client.force_login(self.hospitality)
        url = reverse('running_classroom_transfer') + '?selection=1'

        def transfer(action, **data):
            return self.client.post(url, {'action': action, 'flow': 'timetable', **data},
                                    content_type='application/json')

        now = datetime.combine(self.day, time(8))
        with patch('workspace.running_transfer.local_now', return_value=now):
            periods = transfer('range_periods', from_room=source, start_date=self.day.isoformat(),
                               end_date=later.isoformat()).json()['periods']
            selected = [{field: period[field] for field in ('key', 'room')} for period in periods]
            first, second = [item['key'] for item in selected]
            response = transfer('preview', selected=selected)
            self.assertEqual(response.status_code, 200, response.content)
            preview = response.json()
            self.assertNotIn(first_room, {item['key'] for item in preview['rooms']})
            self.assertIn(first_room, {item['key'] for item in preview['period_rooms'][first]})
            self.assertNotIn(first_room, {item['key'] for item in preview['period_rooms'][second]})
            individual = {'selected': selected, 'keep_schedule': True, 'individual_rooms': True,
                          'destination_campus': 'VSP', 'student_count': 30}
            response = transfer('preview', **individual)
            self.assertEqual(response.status_code, 200, response.content)
            period_rooms = response.json()['period_rooms']
            option = next(item for item in period_rooms[first] if item['key'] == first_room)
            individual['destination_building'] = option['building']
            unscoped = {name: value for name, value in individual.items() if name != 'destination_building'}
            location_response = transfer('preview', scoped_availability=True, **unscoped)
            self.assertEqual(location_response.status_code, 200, location_response.content)
            self.assertEqual(location_response.json()['period_rooms'], {})
            self.assertEqual(len(location_response.json()['periods']), 2)
            building_response = transfer('preview', scoped_availability=True, **individual)
            self.assertEqual(building_response.status_code, 200, building_response.content)
            self.assertEqual(building_response.json()['floor_capacities'], {'1': 60})
            floor_response = transfer('preview', scoped_availability=True, destination_floor=option['floor'],
                                      **individual)
            self.assertEqual(floor_response.status_code, 200, floor_response.content)
            floor_options = floor_response.json()
            self.assertNotIn('periods', floor_options)
            self.assertIn(first_room, floor_options['period_room_keys'][first])
            self.assertNotIn(first_room, floor_options['period_room_keys'][second])
            self.assertTrue(all(room['building'] == option['building'] and room['floor'] == option['floor']
                                for room in floor_options['room_options'].values()))
            assignments = {first: first_room, second: second_room}
            checked = transfer('validate_bulk', destinations=assignments, **individual)
            self.assertEqual(checked.status_code, 200, checked.content)
            invalid_floor = transfer('validate_bulk', destinations=assignments, destination_floor='not-a-floor',
                                     **individual)
            self.assertEqual(invalid_floor.status_code, 400, invalid_floor.content)
            self.assertEqual(set(invalid_floor.json()['assignment_errors']), {first, second})
            occupied = transfer('validate_bulk', destinations=dict.fromkeys(assignments, first_room), **individual)
            self.assertEqual(occupied.status_code, 400, occupied.content)
            self.assertEqual(set(occupied.json()['assignment_errors']), {second})
            payload = {'selected': selected, 'reason': 'Faculty request', 'student_count': 30}
            rejected = transfer('save', destinations={first: first_room, second: first_room}, **payload)
            self.assertContains(rejected, 'Later conflict', status_code=400)
            bulk = {**payload, 'bulk': True, 'keep_schedule': True, 'destination_campus': 'VSP'}
            filters = transfer('preview', **bulk).json()
            building = next(item['key'] for item in filters['buildings'] if 'LIB' in item['key'])
            bulk['destination_building'] = building
            self.assertEqual(filters['period_rooms'], {})
            response = transfer('preview', **bulk)
            self.assertEqual(response.status_code, 200, response.content)
            options = response.json()['period_rooms']
            self.assertTrue(all(room['building'] == building for rooms in options.values() for room in rooms))
            self.assertIn(first_room, {room['key'] for room in options[first]})
            self.assertNotIn(first_room, {room['key'] for room in options[second]})
            review = transfer('validate_bulk', destinations={first: first_room, second: second_room}, **bulk)
            self.assertEqual(review.status_code, 200, review.content)
            self.assertFalse(ClassroomTransfer.objects.exists())
            self.assertFalse(ClassroomTransferRequest.objects.exists())
            conflict.room_key = second_room
            conflict.room_code = '203'
            conflict.save(update_fields=['room_key', 'room_code'])
            rejected = transfer('save', destinations={first: first_room, second: second_room}, **bulk)
            self.assertEqual(rejected.status_code, 400, rejected.content)
            self.assertEqual(set(rejected.json()['assignment_errors']), {second})
            self.assertFalse(ClassroomTransferRequest.objects.exists())
            conflict.room_key = first_room
            conflict.room_code = '201'
            conflict.save(update_fields=['room_key', 'room_code'])
            saved = transfer('save', destinations=assignments, reason=payload['reason'], **individual)
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertEqual(saved.json()['destination_count'], 2)
            self.assertEqual(saved.json()['actor_role'], 'HOSPITALITY')
        moves = ClassroomTransfer.objects.active().order_by('class_date')
        self.assertEqual(list(moves.values_list('class_date', 'original_room_key', 'destination_room_key')), [
            (self.day, source, first_room), (later, source, second_room),
        ])
        first_move, second_move = moves
        self.assertEqual(first_move.request_id, second_move.request_id)
        history = self.client.get(reverse('room_transfer_history'))
        self.assertContains(history, 'Room 201')
        self.assertContains(history, 'Room 203')
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            result = self.client.post(reverse('withdraw_room_transfer', args=('occurrence', first_move.pk)))
            self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(list(moves.values_list('pk', flat=True)), [second_move.pk])
        conflict.refresh_from_db()
        self.assertEqual((conflict.booking_date, conflict.room_key, conflict.status), (later, first_room, 'confirmed'))

    def test_custom_range_is_scoped_to_the_open_room_and_rechecks_each_selected_date(self):
        endpoint = reverse('running_classroom_transfer') + '?selection=1'
        source, second_room, destination = 'VSP|ICT|101', 'VSP|ICT|102', 'VSP|LIB|201'
        next_monday, saturday = self.day + timedelta(days=7), self.day + timedelta(days=5)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 4)).update(capacity=60)
        RoomMaster.objects.using('GITAM').create(
            pk=6, campus_code='VSP', room_code='102', building_code='ICT',
            building_name='ICT', floor_code='2', current_status='A',
            room_category='Class Room', is_active=True,
        )
        for pk, weekday, code, hour in (
            (6, 'Tuesday', '102', 9), (7, 'Saturday', '101', 9),
            (8, 'Tuesday', '101', 9), (9, 'Tuesday', '101', 17),
        ):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday=weekday, from_time=time(hour), to_time=time(hour + 1),
                room_number=code, building_name='ICT', empid='OTHER-ROOM' if pk == 6 else 'OTHER', empname='Other Faculty',
                subject_name='Design', subject_code='ARCH101', sem_flag=self.term, status_flag='A',
            )
        closed = ClassroomMaintenance.objects.create(
            scope='room', campus='VSP', building_key='VSP|ICT', building_name='ICT',
            start_date=saturday, end_date=saturday, duration='short',
        )
        ClassroomMaintenanceRoom.objects.create(maintenance=closed, room_key=source)
        window = ClassroomMaintenanceWindow.objects.create(
            maintenance=closed, date=saturday, start=time(8), end=time(11),
        )
        conflict = ClassroomBooking.objects.create(
            booked_by=self.faculty, campus_code='VSP', building_name='LIB', room_code='201',
            room_key=destination, semester_flag=self.term, booking_date=next_monday,
            from_time=time(10), to_time=time(11), status='confirmed', title='Later conflict',
        )
        self.client.force_login(self.hospitality)

        def submit(action, **values):
            return self.client.post(endpoint, {
                'action': action, 'flow': 'timetable', 'range_selection': True,
                'from_room': source, 'start_date': self.day.isoformat(),
                'end_date': (next_monday + timedelta(days=1)).isoformat(), **values,
            }, content_type='application/json')

        now = datetime.combine(self.day, time(11))
        with patch('workspace.running_transfer.local_now', return_value=now):
            self.assertContains(submit('range_periods', end_date=''), 'valid date range', status_code=400)
            self.assertContains(submit('range_periods', end_date=(self.day - timedelta(days=1)).isoformat()),
                                'Past dates cannot be selected', status_code=400)
            self.assertContains(submit('range_periods', start_date=(self.day - timedelta(days=1)).isoformat()),
                                'Past dates cannot be selected', status_code=400)
            self.assertContains(submit('range_periods', start_date=next_monday.isoformat(), end_date=self.day.isoformat()),
                                'end date cannot be earlier than the start date', status_code=400)
            periods = submit('range_periods').json()['periods']
            self.assertEqual([(item['date'], item['room']) for item in periods], [
                ((self.day + timedelta(days=1)).isoformat(), source),
                (next_monday.isoformat(), source),
                ((next_monday + timedelta(days=1)).isoformat(), source),
            ])
            self.assertEqual(len(submit('range_periods', after_hours=True).json()['periods']), 5)
            self.assertEqual(len(submit('range_periods', weekends=True).json()['periods']), 3)
            window.delete()
            self.assertEqual(len(submit('range_periods', weekends=True).json()['periods']), 4)
            selected = [{key: item[key] for key in ('room', 'key')} for item in periods[:2]]
            other = submit('range_periods', from_room=second_room).json()['periods'][0]
            self.assertContains(submit('preview', selected=[*selected, {'room': other['room'], 'key': other['key']}]),
                                'open classroom only', status_code=400)
            preview = submit('preview', selected=selected)
            self.assertEqual(preview.status_code, 200, preview.content)
            self.assertEqual([item['key'] for item in preview.json()['periods']], [item['key'] for item in selected])
            self.assertNotIn(destination, {item['key'] for item in preview.json()['rooms']})
            self.assertTrue(any('17 Feb' in timing and 'Occupied' in timing
                                for item in preview.json()['conflicts'] for timing in item['periods']))
            payload = {'selected': selected, 'room': destination, 'reason': 'Faculty request', 'student_count': 30}
            self.assertContains(submit('save', **payload), '17 Feb', status_code=400)
            conflict.status = 'cancelled'
            conflict.save(update_fields=['status'])
            response = submit('save', **payload)
            self.assertEqual(response.status_code, 200, response.content)
        active = ClassroomTransfer.objects.active().order_by('class_date')
        self.assertEqual(list(active.values_list('original_room_key', flat=True)), [source, source])
        later = active.last()
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            self.assertEqual(self.client.post(reverse('withdraw_room_transfer', args=('occurrence', later.pk))).status_code, 200)
        self.assertEqual(list(active.values_list('original_room_key', flat=True)), [source])

    def test_reschedule_to_saturday_preserves_original_occurrences_and_audits_withdrawal(self):
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        saturday = self.day + timedelta(days=5)
        next_monday = self.day + timedelta(days=7)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3, 4)).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').create(
            pk=6, campus_code='VSP', weekday='Saturday', from_time=time(15), to_time=time(16),
            room_number='203', building_name='LIB', empid='OTHER', empname='Other Faculty',
            subject_name='Saturday Physics', subject_code='PHY200', sem_flag=self.term, status_flag='A',
        )
        recurring = TimeTableMaster.objects.using('GITAM').get(pk=1)
        _, rooms, aliases = cu._load_room_catalog()
        row = next(row for row in cu._load_timetable(self.term, rooms, aliases, room_key=source) if row['id'] == 1)
        key = cu.exact_transfer_key(row)
        first_key, second_key = f'{self.day}:{key}', f'{next_monday}:{key}'
        periods = [{'key': value, 'room': source} for value in (first_key, second_key)]
        schedule = {
            first_key: {'date': saturday.isoformat(), 'start': '15:00', 'end': '16:00'},
            second_key: {'date': (next_monday + timedelta(days=8)).isoformat(), 'start': '09:00', 'end': '09:50'},
        }
        now = datetime.combine(self.day, time(8))
        self.client.force_login(self.hospitality)
        endpoint = reverse('running_classroom_transfer') + '?selection=1'

        def submit(action, **extra):
            return self.client.post(endpoint, {
                'action': action, 'flow': 'timetable', 'selected': periods, 'destination_campus': 'VSP',
                'schedule': schedule, 'room': destination, 'reason': 'Faculty request', 'student_count': 30, **extra,
            }, content_type='application/json')

        with patch('workspace.running_transfer.local_now', return_value=now):
            preview = submit('preview')
            self.assertEqual(preview.status_code, 200, preview.content)
            self.assertIn(destination, {item['key'] for item in preview.json()['rooms']})
            self.assertContains(submit('save', room='VSP|LIB|203'), 'Saturday Physics', status_code=400)
            self.assertContains(submit('save', room='VSP|LIB|202'), 'Under maintenance', status_code=400)
            clash = submit('preview', schedule={**schedule, first_key: {
                'date': (next_monday + timedelta(days=7)).isoformat(), 'start': '10:00', 'end': '11:00',
            }})
            self.assertContains(clash, 'faculty or class conflict', status_code=400)
            response = submit('save')
            self.assertEqual(response.status_code, 200, response.content)
        first, second = ClassroomTransfer.objects.active().order_by('class_date')
        self.assertEqual((first.class_date, first.from_time, first.destination_date, first.destination_start),
                         (self.day, time(10), saturday, time(15)))
        self.assertFalse(any(r['subject_code'] == 'CS101' for r in cu._load_timetable(
            self.term, rooms, aliases, room_key=source, week_start=self.day,
        )))
        original_popup = self.client.get(reverse('class_utilization'), {
            'room': source, 'date': self.day.isoformat(), 'timetable_popup': '1',
        })
        self.assertContains(original_popup, reverse('room_transfer_details', args=('occurrence', first.pk)))
        original_cell = next(cell for row in original_popup.context['grid_rows'] if row['start_time'] == '10:00'
                             for cell in row['cells'] if cell['day'] == 'Monday')
        self.assertEqual(len(original_cell['transfer_out']), 1)
        next_source = self.client.get(reverse('class_utilization'), {
            'room': source, 'date': next_monday.isoformat(), 'timetable_popup': '1',
        })
        self.assertContains(next_source, reverse('room_transfer_details', args=('occurrence', second.pk)))
        popup = self.client.get(reverse('class_utilization'), {
            'room': destination, 'date': saturday.isoformat(), 'timetable_popup': '1', 'include_weekends': '1',
        })
        self.assertContains(popup, 'data-date="2031-02-15"')
        self.assertContains(popup, reverse('room_transfer_details', args=('occurrence', first.pk)))
        details = self.client.get(reverse('room_transfer_details', args=('occurrence', first.pk)))
        self.assertContains(details, 'Mon, 10 Feb 2031 &middot; 10:00 AM &ndash; 11:00 AM')
        self.assertContains(details, 'Sat, 15 Feb 2031 &middot; 3:00 PM &ndash; 4:00 PM')
        timetable_view = reverse('room_transfer_destination_timetable', args=('occurrence', first.pk))
        view = self.client.get(timetable_view)
        self.assertEqual(view.context['selected_date'], saturday.isoformat())
        self.assertTrue(view.context['include_weekends'])
        self.assertEqual([(row['start_time'], cell['day']) for row in view.context['grid_rows']
                          for cell in row['cells'] if cell.get('transfer_focused')], [('15:00', 'Saturday')])
        self.assertEqual(len(view.context['transfer_destination_weeks']), 2)
        history = self.client.get(reverse('room_transfer_history'))
        self.assertContains(history, '15 Feb 2031')
        self.assertContains(history, '<del>10:00–11:00</del>')
        self.assertContains(history, '15:00–16:00')
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            response = self.client.post(reverse('withdraw_room_transfer', args=('occurrence', first.pk)))
            self.assertEqual(response.status_code, 200, response.content)
        self.assertNotContains(self.client.get(reverse('class_utilization'), {
            'room': source, 'date': self.day.isoformat(), 'timetable_popup': '1',
        }), reverse('room_transfer_details', args=('occurrence', first.pk)))
        self.assertContains(self.client.get(reverse('class_utilization'), {
            'room': source, 'date': next_monday.isoformat(), 'timetable_popup': '1',
        }), reverse('room_transfer_details', args=('occurrence', second.pk)))
        recurring.refresh_from_db()
        self.assertEqual((recurring.weekday, recurring.from_time, recurring.room_number), ('Monday', time(10), '101'))
        source_rows = cu._load_timetable(self.term, rooms, aliases, room_key=source, week_start=self.day)
        self.assertTrue(any(r['subject_code'] == 'CS101' and r['weekday'] == 'Monday' for r in source_rows))
        self.assertFalse(any(r.get('transfer_id') == first.pk for r in cu._load_timetable(
            self.term, rooms, aliases, room_key=destination, week_start=self.day,
        )))
        self.assertTrue(any(r.get('transfer_id') == second.pk and r['weekday'] == 'Tuesday'
                            for r in cu._load_timetable(self.term, rooms, aliases, room_key=destination,
                                                        week_start=next_monday + timedelta(days=7))))

    def test_explicit_destination_checks_every_slot_and_rechecks_before_saving(self):
        self.client.force_login(self.admin)
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3)).update(capacity=60)
        _, rooms, aliases = cu._load_room_catalog()
        row = next(row for row in cu._load_timetable(self.term, rooms, aliases, room_key=source) if row['id'] == 1)
        occurrence = cu.exact_transfer_key(row)
        keys = [f'{day}:{occurrence}' for day in (self.day, self.day + timedelta(days=7))]
        first, second = self.day + timedelta(days=1), self.day + timedelta(days=10)
        schedule = {
            keys[0]: {'date': first.isoformat(), 'start': '13:00', 'end': '14:00'},
            keys[1]: {'date': second.isoformat(), 'start': '11:00', 'end': '12:00'},
        }
        endpoint = reverse('running_classroom_transfer') + '?selection=1'

        def submit(action, **overrides):
            payload = {
                'action': action, 'flow': 'timetable', 'selected': [{'key': key, 'room': source} for key in keys],
                'explicit_destination': True, 'schedule': schedule, 'room': destination,
                'reason': 'Faculty request', 'student_count': 30,
            }
            return self.client.post(endpoint, {**payload, **overrides}, content_type='application/json')

        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(8))):
            sources = submit('source_summary', schedule={})
            self.assertEqual([period['key'] for period in sources.json()['periods']], keys)
            self.assertNotIn('rooms', sources.json())
            self.assertEqual(submit('save', schedule={keys[0]: schedule[keys[0]]}).status_code, 400)
            self.assertEqual(submit('save', schedule=dict.fromkeys(keys, schedule[keys[0]])).status_code, 400)
            self.assertContains(submit('validate_destination', room='VSP|LIB|202'), 'Under maintenance', status_code=400)
            checked = submit('validate_destination')
            self.assertEqual(checked.status_code, 200, checked.content)
            self.assertTrue(checked.json()['faculty_available'])
            self.assertTrue(checked.json()['room_available'])

            conflict = TimeTableMaster.objects.using('GITAM').create(
                pk=8, campus_code='BLR', weekday='Thursday', from_time=time(11, 45), to_time=time(12, 30),
                room_number='101', building_name='MAIN', empid=self.faculty.emp_id, empname='Faculty Example',
                subject_name='Database Systems', subject_code='CS404', sem_flag=self.term, status_flag='A',
            )
            booking = ClassroomBooking.objects.create(
                booked_by=self.admin, campus_code='VSP', building_name='LIB', room_code='201',
                room_key=destination, booking_date=first, from_time=time(12, 45), to_time=time(13, 15),
                semester_flag=self.term, status='confirmed', title='Approved lab',
            )
            failed = submit('save')
            self.assertContains(failed, 'CS404 Database Systems', status_code=400)
            self.assertIn('11:45\u201312:30', failed.json()['validation_issues']['faculty'])
            self.assertContains(failed, 'Approved lab', status_code=400)
            self.assertFalse(ClassroomTransferRequest.objects.exists())
            self.assertFalse(ClassroomTransfer.objects.exists())

            conflict.delete(using='GITAM')
            booking.delete()
            with patch('workspace.running_transfer.ClassroomTransfer.objects.create', side_effect=DatabaseError):
                self.assertEqual(submit('save').status_code, 409)
                self.assertFalse(ClassroomTransferRequest.objects.exists())
            saved = submit('save')
            self.assertEqual(saved.status_code, 200, saved.content)

        self.assertEqual(list(ClassroomTransfer.objects.order_by('class_date').values_list(
            'destination_room_key', 'destination_date', 'destination_start', 'destination_end',
        )), [(destination, first, time(13), time(14)), (destination, second, time(11), time(12))])

    def test_timetable_spans_an_uninterrupted_class_and_marks_it_in_session(self):
        self.client.force_login(self.admin)
        TimeTableMaster.objects.using('GITAM').filter(pk=3).delete()
        TimeTableMaster.objects.using('GITAM').filter(pk=1).update(to_time=time(12))
        with patch('workspace.class_utilization.timezone', wraps=cu.timezone) as timetable_clock:
            timetable_clock.now.return_value = datetime.combine(self.day, time(10, 30))
            response = self.client.get(reverse('class_utilization'), {
                'room': 'VSP|ICT|101', 'date': self.day.isoformat(), 'timetable_popup': '1',
            })
        self.assertContains(response, 'data-day="Monday" rowspan="2"')
        self.assertContains(response, 'data-subject-code="CS101"', count=1)
        self.assertContains(response, 'cu-slot-in-session')
        self.assertContains(response, '<span class="cu-slot-duration">Now</span>', html=True)
        self.assertContains(response, '>BOOK<')

    def test_room_only_transfer_keeps_original_slots_for_all_source_selection_shapes(self):
        self.client.force_login(self.admin)
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3)).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').filter(pk__in=(1, 3)).update(subject_type='T')
        for pk, weekday, hour in ((8, 'Monday', 13), (9, 'Wednesday', 10)):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday=weekday, from_time=time(hour), to_time=time(hour + 1),
                room_number='101', building_name='ICT', empid=self.faculty.emp_id, empname='Faculty Example',
                subject_name='Networks', subject_code='CS101', subject_type='T', sem_flag=self.term, status_flag='A',
            )
        for pk, hour in ((11, 14), (12, 15)):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday='Monday', from_time=time(hour), to_time=time(hour + 1),
                room_number='201', building_name='LIB', empid=f'OTHER{pk}', empname=f'Faculty {pk}',
                subject_name='Existing class', subject_code=f'EX{pk}', sem_flag=self.term, status_flag='A',
            )
        endpoint = reverse('running_classroom_transfer') + '?selection=1'

        def submit(action, **details):
            return self.client.post(endpoint, {'action': action, 'flow': 'timetable', **details},
                                    content_type='application/json')

        def room_timetable(room, day):
            return self.client.get(reverse('class_utilization'), {
                'room': room, 'date': day.isoformat(), 'timetable_popup': '1',
            })

        def existing_cards(response):
            return re.findall(r'<button\b[^>]*\bdata-subject-code="EX1[12]"[^>]*>', response.content.decode())

        clock = datetime.combine(self.day, time(8))
        with patch('workspace.class_utilization.timezone', wraps=cu.timezone) as timetable_clock:
            timetable_clock.now.return_value = clock
            original_cards = existing_cards(room_timetable(destination, self.day))
        self.assertEqual(len(original_cards), 2)

        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(8))):
            available = submit('range_periods', from_room=source, start_date=self.day.isoformat(),
                               end_date=(self.day + timedelta(days=13)).isoformat())
            self.assertEqual(available.status_code, 200, available.content)
            periods = available.json()['periods']
            self.assertEqual(len(periods), 6)
            for label, indices in (
                ('single period', (0,)), ('multiple periods', (0, 1)), ('entire day', (0, 1)),
                ('multiple days', (0, 2)), ('entire week', (0, 1, 2)), ('multiple weeks', tuple(range(6))),
                ('custom date range', (2, 3, 4)),
            ):
                with self.subTest(selection=label):
                    picked = [periods[index] for index in indices]
                    selected = [{'key': period['key'], 'room': period['room']} for period in picked]
                    details = {'selected': selected, 'room': destination, 'student_count': 30,
                               'keep_schedule': True,
                               'range_selection': label == 'custom date range', 'from_room': source}
                    preview = submit('preview', **details)
                    self.assertEqual(preview.status_code, 200, preview.content)
                    self.assertEqual(len(preview.json()['periods']), len(picked))
                    self.assertIn('VSP', preview.json()['campuses'])
                    offered_rooms = {item['key'] for item in preview.json()['rooms']}
                    self.assertIn(destination, offered_rooms)
                    self.assertNotIn('VSP|LIB|202', offered_rooms)
                    checked = submit('validate_destination', **details)
                    self.assertEqual(checked.status_code, 200, checked.content)
                    self.assertEqual(checked.json()['schedule'], {
                        period['key']: {'date': period['date'], 'start': period['start'], 'end': period['end']}
                        for period in picked
                    })
                    if label == 'single period':
                        tampered = submit('save', reason='Faculty request', **details, schedule={
                            picked[0]['key']: {'date': picked[0]['date'], 'start': '15:00', 'end': '16:00'},
                        })
                        self.assertContains(tampered, 'keep the selected dates and times', status_code=400)
                        conflict = TimeTableMaster.objects.using('GITAM').create(
                            pk=10, campus_code='BLR', weekday='Monday', from_time=time(10, 45), to_time=time(11, 30),
                            room_number='101', building_name='MAIN', empid=self.faculty.emp_id, empname='Faculty Example',
                            subject_name='Databases', subject_code='CS404', sem_flag=self.term, status_flag='A',
                        )
                        rejected = submit('save', reason='Faculty request', **details)
                        self.assertContains(rejected, 'CS404 Databases', status_code=400)
                        self.assertFalse(ClassroomTransfer.objects.exists())
                        conflict.delete(using='GITAM')
                        unavailable = submit('validate_destination', **{**details, 'room': 'VSP|LIB|202'})
                        self.assertContains(unavailable, 'Under maintenance', status_code=400)
                        booking = ClassroomBooking.objects.create(
                            booked_by=self.admin, campus_code='VSP', building_name='LIB', room_code='201',
                            room_key=destination, booking_date=self.day, from_time=time(9, 30), to_time=time(10, 15),
                            semester_flag=self.term, status='confirmed', title='Overlap booking',
                        )
                        blocked_preview = submit('preview', **details)
                        self.assertEqual(blocked_preview.status_code, 200, blocked_preview.content)
                        self.assertNotIn(destination, {item['key'] for item in blocked_preview.json()['rooms']})
                        self.assertContains(submit('save', reason='Faculty request', **details),
                                            'Overlap booking', status_code=400)
                        self.assertFalse(ClassroomTransfer.objects.exists())
                        booking.delete()
                    saved = submit('save', reason='Faculty request', **details)
                    self.assertEqual(saved.status_code, 200, saved.content)
                    self.assertEqual(ClassroomTransfer.objects.active().count(), len(picked))
                    self.assertFalse(ClassroomTransfer.objects.active().filter(destination_date__isnull=False).exists())
                    if label in ('single period', 'multiple periods'):
                        with patch('workspace.class_utilization.timezone', wraps=cu.timezone) as timetable_clock:
                            timetable_clock.now.return_value = clock
                            for _ in range(2):
                                moved = room_timetable(destination, self.day)
                                self.assertEqual(existing_cards(moved), original_cards)
                                self.assertContains(moved, 'class="cu-transferred-slot"', count=len(picked))
                                self.assertContains(moved, '>BOOK<')
                            self.assertContains(room_timetable(source, self.day), 'cu-transfer-out')
                            following = room_timetable(destination, self.day + timedelta(days=7))
                            self.assertNotContains(following, 'class="cu-transferred-slot"')
                            self.assertEqual(len(existing_cards(following)), 2)
                    ClassroomTransfer.objects.all().delete()
                    ClassroomTransferRequest.objects.all().delete()

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_maintenance_transfer_discovers_current_future_and_approved_periods(self):
        hod, hoi = self.make_user('HOD'), self.make_user('HOI')
        User.objects.filter(pk__in=(self.faculty.pk, hod.pk)).update(dept_code='CSE')
        self.client.force_login(self.hospitality)
        source, library, alternate = 'VSP|ICT|101', 'VSP|LIB|201', 'VSP|LIB|203'
        now = datetime.combine(self.day, time(10, 15))
        tomorrow = self.day + timedelta(days=1)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 4)).update(capacity=60)
        RoomMaster.objects.using('GITAM').create(
            campus_code='VSP', room_code='204', building_code='LIB', building_name='LIB',
            floor_code='1', current_status='A', room_category='Class Room', is_active=True, capacity=60,
        )
        TimeTableMaster.objects.using('GITAM').create(
            campus_code='VSP', weekday='Monday', from_time=time(10), to_time=time(11),
            room_number='101', building_name='ICT', empid='SECOND', empname='Second instructor',
            subject_name='Concurrent course', subject_code='CS103', sem_flag=self.term, status_flag='A',
        )
        TimeTableMaster.objects.using('GITAM').create(
            campus_code='VSP', weekday='Tuesday', from_time=time(10), to_time=time(11),
            room_number='101', building_name='ICT', empid=self.faculty.emp_id, empname='Faculty',
            subject_name='Future course', subject_code='CS202', sem_flag=self.term, status_flag='A',
        )
        booking = ClassroomBooking.objects.create(
            booked_by=self.hospitality, campus_code='VSP', building_name='ICT', room_code='101', room_key=source,
            semester_flag=self.term, booking_date=self.day, from_time=time(11), to_time=time(12),
            status='hod_approved', title='Approved booking',
        )
        ClassroomBooking.objects.create(
            booked_by=self.admin, campus_code='VSP', building_name='LIB', room_code='203', room_key=alternate,
            semester_flag=self.term, booking_date=tomorrow, from_time=time(10), to_time=time(11),
            status='confirmed', title='Destination booking',
        )
        endpoint = reverse('running_classroom_transfer') + '?selection=1'
        maintenance = {'start_date': self.day.isoformat(), 'start_time': '10:15',
                       'end_date': tomorrow.isoformat(), 'end_time': '12:00', 'description': 'Repair classroom'}

        def submit(action, **overrides):
            payload = {'action': action, 'flow': 'timetable', 'from_room': source, 'selected': [],
                       'reason': 'Room maintenance', 'maintenance': maintenance, 'student_count': 30,
                       'destination_campus': 'VSP', **overrides}
            return self.client.post(endpoint, payload, content_type='application/json')

        with patch('workspace.running_transfer.local_now', return_value=now), patch(
            'workspace.classroom_maintenance.local_now', return_value=now,
        ):
            preview = submit('maintenance_preview')
            self.assertEqual(preview.status_code, 200, preview.content)
            periods = preview.json()['periods']
            self.assertEqual(len(periods), 4)
            self.assertEqual([period['current'] for period in periods], [True, True, False, False])
            self.assertTrue(all(period['affected'] for period in periods))
            self.assertEqual(periods[-1]['subject_code'], 'CS202')
            common_review = submit('maintenance_preview', single_destination=True).json()
            self.assertEqual(common_review['rooms'], [])
            self.assertIn('overlap', common_review['validation_issues']['room'])
            future_maintenance = {**maintenance, 'start_date': tomorrow.isoformat(), 'start_time': '10:00'}
            shared = submit('maintenance_preview', single_destination=True, maintenance=future_maintenance).json()
            self.assertIn(library, {room['key'] for room in shared['rooms']})
            self.assertNotIn(alternate, {room['key'] for room in shared['rooms']})
            with transaction.atomic():
                response = submit('save', room=library, reviewed_periods=[item['key'] for item in shared['periods']],
                                  maintenance=future_maintenance)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(ClassroomTransfer.objects.get().destination_room_key, library)
                transaction.set_rollback(True)
            self.assertNotIn(alternate, {room['key'] for room in periods[0]['rooms']})
            self.assertNotIn(alternate, {room['key'] for room in periods[-1]['rooms']})
            early = submit('maintenance_preview', maintenance={**maintenance, 'start_time': '09:00'})
            self.assertEqual(early.status_code, 400)
            self.assertIn('start_time', early.json()['maintenance_errors'])
            reversed_window = submit('maintenance_preview', maintenance={**maintenance, 'end_date': self.day.isoformat(),
                                                                         'end_time': '10:00'})
            self.assertEqual(reversed_window.status_code, 400)
            self.assertIn('end_time', reversed_window.json()['maintenance_errors'])
            invalid_date = submit('maintenance_preview', maintenance={**maintenance, 'start_date': '2031-02-30'})
            self.assertEqual(invalid_date.status_code, 400)
            self.assertIn('start_date', invalid_date.json()['maintenance_errors'])
            self.assertEqual(submit('maintenance_preview', reason='Projector / AC not working',
                                    maintenance={**maintenance, 'end_date': (self.day + timedelta(days=6)).isoformat()}).status_code, 200)
            destinations = dict.fromkeys((period['key'] for period in periods), library)
            self.assertContains(submit('save', destinations=destinations), 'overlap for the same classroom', status_code=400)
            destinations[periods[1]['key']] = 'VSP|LIB|204'
            destinations[periods[2]['key']] = alternate
            missing_description = submit('save', destinations=destinations, maintenance={**maintenance, 'description': '   '})
            self.assertEqual(missing_description.status_code, 400)
            self.assertIn('description', missing_description.json()['maintenance_errors'])
            self.assertFalse(ClassroomTransferRequest.objects.exists())
            self.assertEqual(submit('save', destinations={periods[0]['key']: library}).status_code, 400)
            self.assertEqual(submit('save', destinations={**destinations, periods[0]['key']: alternate}).status_code, 400)
            for target in ('workspace.running_transfer.ClassroomTransfer.objects.create',
                           'workspace.classroom_maintenance.add_maintenance_windows'):
                with self.subTest(failing_write=target), patch(target, side_effect=DatabaseError):
                    self.assertEqual(submit('save', destinations=destinations).status_code, 409)
                    self.assertFalse(ClassroomTransferRequest.objects.exists())
                    self.assertFalse(ClassroomTransfer.objects.exists())
                    self.assertFalse(ClassroomMaintenance.objects.exists())
                    booking.refresh_from_db()
                    self.assertEqual(booking.room_key, source)
            self.assertEqual(len(getattr(mail, 'outbox', [])), 0)
            saved = submit('save', destinations=destinations)
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertEqual({address for message in mail.outbox for address in message.to}, {hod.email, hoi.email})
            self.assertEqual(len(mail.outbox), 4)
            self.assertTrue(all('CS101' in message.body and 'Updated classroom' in message.body for message in mail.outbox))
            record = ClassroomMaintenance.objects.get()
            self.assertEqual(record.pk, saved.json()['maintenance_id'])
            self.assertEqual(record.transfer.occurrences.count(), 3)
            self.assertEqual(record.rooms.get().room_key, source)
            self.assertEqual(record.windows.count(), 2)
            self.assertEqual(record.windows.first().start, time(10, 15))
            self.assertEqual(record.windows.last().end, time(12))
            booking.refresh_from_db()
            self.assertEqual((booking.room_key, booking.status), (alternate, 'hod_approved'))
            self.assertEqual(submit('save', destinations=destinations).status_code, 400)
            self.assertEqual(ClassroomMaintenance.objects.count(), 1)
            self.assertNotContains(self.client.get(reverse('room_transfer_history')), f'Maintenance #{record.pk}')
            self.client.force_login(hod)
            scoped_history = self.client.get(reverse('room_transfer_history'), {'open': f'transfer-group-{record.transfer_id}'})
            self.assertContains(scoped_history, 'CS101')
            self.assertNotContains(scoped_history, 'Concurrent course')
            self.client.force_login(hoi)
            institution_history = self.client.get(reverse('room_transfer_history'), {'open': f'transfer-group-{record.transfer_id}'})
            self.assertContains(institution_history, 'Concurrent course')
            self.assertNotContains(institution_history, 'data-withdraw-url')
            self.client.force_login(self.admin)
            self.assertContains(self.client.get(reverse('classroom_maintenance')), f'Transfer #{record.transfer_id}')
            from .classroom_maintenance import maintenance_blocks

            self.assertTrue(maintenance_blocks(source, tomorrow, time(10), time(11)))
            self.assertFalse(maintenance_blocks(source, tomorrow, time(12), time(13)))
            self.assertFalse(maintenance_blocks(library, tomorrow, time(10), time(11)))
            finish = reverse('finish_classroom_maintenance', args=[record.pk])
            self.assertEqual(self.client.post(finish, {'action': 'complete'}, content_type='application/json').status_code, 403)
            self.client.force_login(self.hospitality)
            self.assertEqual(self.client.post(finish, {'action': 'complete'}, content_type='application/json').status_code, 200)
            self.assertFalse(maintenance_blocks(source, tomorrow, time(10), time(11)))

    def test_standalone_maintenance_offers_transfer_for_conflicts_and_accepts_an_empty_room(self):
        self.client.force_login(self.admin)
        endpoint = reverse('schedule_classroom_maintenance')
        source = 'VSP|ICT|101'
        day = self.day.isoformat()
        payload = {'action': 'preview', 'scope': 'room', 'room': source, 'building': 'VSP|ICT',
                   'reasons': ['Electrical Issue'], 'selections': [{'date': day, 'start': '10:00', 'end': '11:00'}]}
        with patch('workspace.classroom_maintenance.local_now', return_value=datetime.combine(self.day, time(8))):
            conflict = self.client.post(endpoint, payload, content_type='application/json')
            self.assertEqual(conflict.status_code, 200, conflict.content)
            self.assertEqual(conflict.json()['transfer_room'], source)
            empty = {**payload, 'room': 'VSP|LIB|201', 'building': 'VSP|LIB'}
            preview = self.client.post(endpoint, empty, content_type='application/json').json()
            self.assertFalse(preview['blocking'])
            self.assertEqual(preview['transfer_room'], '')
            saved = self.client.post(endpoint, {**empty, 'action': 'save', 'token': preview['token']},
                                     content_type='application/json')
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertIsNone(ClassroomMaintenance.objects.get().transfer_id)

    def test_transfer_only_reasons_ignore_stale_maintenance_fields(self):
        self.client.force_login(self.admin)
        source = 'VSP|ICT|101'
        now = datetime.combine(self.day, time(8))
        day = self.day.isoformat()
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        endpoint = reverse('running_classroom_transfer') + '?selection=1'
        with patch('workspace.running_transfer.local_now', return_value=now):
            response = self.client.post(endpoint, {'action': 'range_periods', 'flow': 'timetable', 'from_room': source,
                                                   'start_date': day, 'end_date': day}, content_type='application/json')
            period = response.json()['periods'][0]
            for reason in ('Room too small', 'Exam scheduling', 'Special event', 'Faculty request',
                           'Lab equipment needed', 'Accessibility needs', 'Other',
                           'Projector / AC not working', 'Room maintenance'):
                with self.subTest(reason=reason):
                    payload = {
                        'action': 'save', 'flow': 'timetable', 'keep_schedule': True,
                        'selected': [{'key': period['key'], 'room': source}],
                        'room': 'VSP|LIB|201', 'student_count': 30,
                        'reason': reason, 'remarks': 'Transfer only',
                    }
                    if reason not in ('Projector / AC not working', 'Room maintenance'):
                        payload['maintenance'] = {'start_date': 'invalid'}
                    response = self.client.post(endpoint, payload, content_type='application/json')
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertIsNone(response.json()['maintenance_id'])
                    self.assertFalse(ClassroomMaintenance.objects.exists())
                    ClassroomTransfer.objects.all().delete()
                    ClassroomTransferRequest.objects.all().delete()

    def test_co_located_sections_keep_their_shared_slot_on_transfer(self):
        self.client.force_login(self.admin)
        source = 'VSP|ICT|101'
        timetable = TimeTableMaster.objects.using('GITAM')
        timetable.filter(pk=3).update(empid='SECOND', empname='Second instructor')
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        endpoint = reverse('running_classroom_transfer') + '?selection=1'

        def submit(action, **details):
            return self.client.post(endpoint, {'action': action, 'flow': 'timetable', **details},
                                    content_type='application/json')

        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(8))):
            periods = submit('range_periods', from_room=source, start_date=self.day.isoformat(),
                             end_date=self.day.isoformat()).json()['periods']
            self.assertEqual(len(periods), 2)
            details = {
                'keep_schedule': True, 'student_count': 30, 'room': 'VSP|LIB|201',
                'selected': [{'key': period['key'], 'room': source} for period in periods],
            }
            checked = submit('validate_destination', **details)
            self.assertEqual(checked.status_code, 200, checked.content)
            timetable.filter(pk=3).update(subject_code='CS102')
            updated = submit('range_periods', from_room=source, start_date=self.day.isoformat(),
                             end_date=self.day.isoformat()).json()['periods']
            details['selected'] = [{'key': period['key'], 'room': source} for period in updated]
            self.assertContains(submit('validate_destination', **details), 'selected periods overlap', status_code=400)

    def test_individual_time_edits_recheck_every_occurrence_and_preserve_dates(self):
        self.client.force_login(self.admin)
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3)).update(capacity=60)
        timetable = TimeTableMaster.objects.using('GITAM')
        timetable.filter(pk__in=(1, 3)).update(subject_type='T', to_time=time(12))
        timetable.create(
            pk=8, campus_code='VSP', weekday='Monday', from_time=time(13), to_time=time(13, 50),
            room_number='101', building_name='ICT', empid=self.faculty.emp_id, subject_type='T',
            subject_name='Networks', subject_code='CS101', sem_flag=self.term, status_flag='A',
        )
        timetable.create(
            pk=10, campus_code='VSP', weekday='Wednesday', from_time=time(9, 30), to_time=time(10, 20),
            room_number='101', building_name='ICT', empid=self.faculty.emp_id, subject_type='T',
            subject_name='Networks', subject_code='CS101', sem_flag=self.term, status_flag='A',
        )
        wednesday = self.day + timedelta(days=2)
        endpoint = reverse('running_classroom_transfer') + '?selection=1'

        def submit(action, **details):
            return self.client.post(endpoint, {'action': action, 'flow': 'timetable', **details},
                                    content_type='application/json')

        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(8))):
            week = submit('range_periods', from_room=source, start_date=self.day.isoformat(),
                          end_date=(self.day + timedelta(days=6)).isoformat()).json()['periods']
            self.assertEqual(len(week), 3)
            details = {
                'keep_schedule': True, 'student_count': 30, 'room': destination,
                'selected': [{'key': period['key'], 'room': source} for period in reversed(week)],
            }
            original = submit('validate_destination', **details).json()['schedule']
            self.assertEqual(original[week[0]['key']]['end'], '12:00:00')
            for start, end, message in (
                ('11:00', '13:30', 'cannot exceed the original duration'),
                ('11:00', '10:00', 'New End Time must be later'),
                ('07:00', '09:00', 'choose a time within 08:00'),
            ):
                self.assertContains(submit('validate_destination', **details, period_times={
                    week[0]['key']: {'start': start, 'end': end},
                }),
                                    message, status_code=400)
            self.assertContains(submit('validate_destination', **details, period_times={
                week[1]['key']: {'start': '14:00', 'end': '15:00'},
            }), 'cannot exceed the original duration', status_code=400)
            overlapping_times = {
                week[0]['key']: {'start': '12:00', 'end': '13:20'},
            }
            preview = submit('preview', **details, period_times=overlapping_times)
            warning = preview.json()['validation_issues']['room']
            self.assertIn('selected periods overlap', warning)
            self.assertIn('12:00–13:20', warning)
            self.assertIn('13:00–13:50', warning)
            self.assertEqual(preview.json()['rooms'], [])
            self.assertContains(submit('validate_destination', **details, period_times=overlapping_times),
                                'selected periods overlap', status_code=400)
            self.assertContains(submit('validate_destination', **details, period_times={
                week[0]['key']: {'date': wednesday.isoformat(), 'start': '11:00', 'end': '13:00'},
            }), 'only a start and end time', status_code=400)
            details['period_times'] = {
                week[0]['key']: {'start': '11:00', 'end': '13:00'},
                week[1]['key']: {'start': '14:00', 'end': '14:50'},
            }
            checked = submit('validate_destination', **details)
            self.assertEqual(checked.status_code, 200, checked.content)
            schedule = checked.json()['schedule']
            self.assertEqual(schedule[week[0]['key']], {'date': self.day.isoformat(), 'start': '11:00:00', 'end': '13:00:00'})
            self.assertEqual(schedule[week[1]['key']], {'date': self.day.isoformat(), 'start': '14:00:00', 'end': '14:50:00'})
            self.assertEqual(schedule[week[2]['key']], {'date': wednesday.isoformat(), 'start': '09:30:00', 'end': '10:20:00'})
            alternate = submit('validate_destination', **{**details, 'room': 'VSP|LIB|202'})
            self.assertContains(alternate, 'Under maintenance', status_code=400)

            conflict = timetable.create(
                pk=9, campus_code='BLR', weekday='Monday', from_time=time(12, 45), to_time=time(13, 15),
                room_number='101', building_name='MAIN', empid=self.faculty.emp_id, empname='Faculty Example',
                subject_name='Databases', subject_code='CS404', subject_type='T', sem_flag=self.term, status_flag='A',
            )
            booking = ClassroomBooking.objects.create(
                booked_by=self.admin, campus_code='VSP', building_name='LIB', room_code='201',
                room_key=destination, booking_date=self.day, from_time=time(14, 15), to_time=time(14, 30),
                semester_flag=self.term, status='confirmed', title='New time booking conflict',
            )
            preview = submit('preview', **details)
            self.assertEqual(preview.status_code, 200, preview.content)
            self.assertNotIn(destination, {item['key'] for item in preview.json()['rooms']})
            rejected = submit('save', **details, reason='Faculty request')
            self.assertContains(rejected, 'CS404 Databases', status_code=400)
            self.assertContains(rejected, 'New time booking conflict', status_code=400)
            self.assertFalse(ClassroomTransfer.objects.exists())
            conflict.delete(using='GITAM')
            booking.delete()

            saved = submit('save', **details, reason='Faculty request')
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertEqual(saved.json()['schedule'], schedule)
            self.assertEqual(list(ClassroomTransfer.objects.order_by('class_date', 'from_time').values_list(
                'class_date', 'destination_date', 'from_time', 'to_time', 'destination_start', 'destination_end',
            )), [(self.day, self.day, time(10), time(12), time(11), time(13)),
                  (self.day, self.day, time(13), time(13, 50), time(14), time(14, 50)),
                  (wednesday, None, time(9, 30), time(10, 20), None, None)])

    def test_all_available_classroom_categories_are_offered_for_any_subject_type(self):
        self.client.force_login(self.admin)
        rooms = RoomMaster.objects.using('GITAM')
        timetable = TimeTableMaster.objects.using('GITAM')
        for pk, category in ((1, 'L1'), (2, 'L2'), (4, 'General')):
            rooms.filter(pk=pk).update(room_category=category, capacity=60)
        rooms.create(pk=6, campus_code='VSP', building_code='LIB', building_name='LIB',
                     floor_code='2', room_code='204', room_category='General', theory_lab='LAB',
                     capacity=60, is_active=True, current_status='A')
        timetable.filter(pk=2).update(from_time=time(12), to_time=time(13))
        endpoint = reverse('running_classroom_transfer') + '?selection=1'

        def submit(action, **data):
            return self.client.post(endpoint, {'action': action, 'flow': 'timetable', **data},
                                    content_type='application/json')

        def selection(source):
            response = submit('range_periods', from_room=source, start_date=self.day.isoformat(),
                              end_date=self.day.isoformat())
            self.assertEqual(response.status_code, 200, response.content)
            period = response.json()['periods'][0]
            return {'selected': [{'key': period['key'], 'room': source}], 'keep_schedule': True, 'student_count': 30}

        rooms.create(pk=7, campus_code='VSP', building_code='LIB', building_name='LIB',
                     floor_code='1', room_code='205', room_category='L1',
                     capacity=60, is_active=True, current_status='A')
        rooms.create(pk=8, campus_code='VSP', building_code='LIB', building_name='LIB',
                     floor_code='0', room_code='206', room_category='Class Room',
                     capacity=None, is_active=True, current_status='A')
        source = 'VSP|ICT|101'
        expected = {'VSP|LIB|201', 'VSP|LIB|203', 'VSP|LIB|204', 'VSP|LIB|205', 'VSP|LIB|206'}
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(8))):
            details = {**selection(source), 'individual_rooms': True}
            building = submit('preview', **details, scoped_availability=True, destination_building='VSP|LIB').json()
            self.assertNotIn('0', building['floor_capacities'])
            self.assertContains(submit('validate_destination', **details, room='VSP|LIB|206'),
                                'Capacity not recorded', status_code=400)
            self.assertContains(submit('save', **details, room='VSP|LIB|206', reason='Faculty request'),
                                'Capacity not recorded', status_code=400)
            self.assertFalse(ClassroomTransfer.objects.exists())
            rooms.filter(pk=1).update(capacity=65)
            fresh = submit('validate_destination', **details, room='VSP|LIB|201')
            self.assertEqual(fresh.status_code, 200, fresh.content)
            self.assertEqual(fresh.json()['source_capacities'][source], 65)
            for subject_type, destination in (('T', 'VSP|LIB|204'), ('P', 'VSP|LIB|201'), (None, 'VSP|LIB|206')):
                with self.subTest(subject_type=subject_type):
                    timetable.filter(pk__in=(1, 3)).update(subject_type=subject_type)
                    details = selection(source)
                    preview = submit('preview', **details)
                    self.assertEqual(preview.status_code, 200, preview.content)
                    self.assertEqual({item['key'] for item in preview.json()['rooms']}, expected)
                    library = next(item for item in preview.json()['buildings'] if item['key'] == 'VSP|LIB')
                    self.assertIn('0', library['floors'])
                    missing_capacity = next(item for item in preview.json()['rooms'] if item['key'] == 'VSP|LIB|206')
                    self.assertEqual(missing_capacity['floor'], '0')
                    self.assertIsNone(missing_capacity['capacity'])
                    self.assertEqual({item['category'] for item in preview.json()['rooms']},
                                     {'Lab', 'L1', 'L2', 'General', 'Class Room'})
                    response = submit('validate_destination', **details, room=destination)
                    self.assertEqual(response.status_code, 200, response.content)
                    saved = submit('save', **details, room=destination, reason='Faculty request')
                    self.assertEqual(saved.status_code, 200, saved.content)
                    transfer = ClassroomTransfer.objects.get()
                    self.assertEqual(
                        (transfer.class_date, transfer.from_time, transfer.to_time, transfer.destination_room_key),
                        (self.day, time(10), time(11), destination),
                    )
                    ClassroomTransfer.objects.all().delete()

            ClassroomBooking.objects.create(
                booked_by=self.admin, campus_code='VSP', building_name='LIB', room_code='206',
                room_key='VSP|LIB|206', booking_date=self.day, from_time=time(10, 30), to_time=time(11, 30),
                semester_flag=self.term, status='confirmed', title='Room with unrecorded capacity already booked',
            )
            preview = submit('preview', **selection(source))
            self.assertEqual(preview.status_code, 200, preview.content)
            self.assertEqual({room['key'] for room in preview.json()['rooms']}, expected - {'VSP|LIB|206'})

    def test_rescheduled_booking_can_change_campus_and_restores_original_time(self):
        source, destination = 'VSP|ICT|101', 'BLR|MAIN|101'
        RoomMaster.objects.using('GITAM').filter(pk=5).update(capacity=60)
        next_saturday = self.day + timedelta(days=12)
        booking = ClassroomBooking.objects.create(
            booked_by=self.faculty, campus_code='VSP', building_name='ICT', room_code='101',
            room_key=source, semester_flag=self.term, booking_date=self.day,
            from_time=time(12), to_time=time(13), status='confirmed', title='Project Lab',
        )
        key = f'{self.day}:booking-{booking.pk}'
        now = datetime.combine(self.day, time(8))
        self.client.force_login(self.hospitality)
        url = reverse('running_classroom_transfer') + '?selection=1'
        with patch('workspace.running_transfer.local_now', return_value=now):
            response = self.client.post(url, {
                'action': 'save', 'flow': 'timetable', 'selected': [{'room': source, 'key': key}],
                'schedule': {key: {'date': next_saturday.isoformat(), 'start': '13:00', 'end': '14:30'}},
                'destination_campus': 'BLR', 'room': destination, 'reason': 'Faculty request', 'student_count': 20,
            }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        booking.refresh_from_db()
        self.assertEqual((booking.room_key, booking.booking_date, booking.from_time, booking.to_time),
                         (destination, next_saturday, time(13), time(14, 30)))
        group = ClassroomTransferRequest.objects.get(transfer_type='immediate')
        detail = reverse('room_transfer_details', args=('booking', group.pk)) + f'?booking={booking.pk}'
        source_popup = self.client.get(reverse('class_utilization'), {
            'room': source, 'date': self.day.isoformat(), 'timetable_popup': '1',
        })
        self.assertContains(source_popup, f'data-transfer-details="{detail}"')
        cell = next(cell for row in source_popup.context['grid_rows'] if row['start_time'] == '12:00'
                    for cell in row['cells'] if cell['day'] == 'Monday')
        self.assertTrue(cell['free_rooms'])
        self.assertEqual(len(cell['transfer_out']), 1)
        timetable_view = reverse('room_transfer_destination_timetable', args=('booking', group.pk)) + f'?booking={booking.pk}'
        self.assertContains(self.client.get(detail), f'data-transfer-timetable="{timetable_view}"')
        view = self.client.get(timetable_view)
        self.assertEqual(view.status_code, 200)
        self.assertEqual(view.context['selected_room_key'], destination)
        self.assertEqual([(row['start_time'], cell['day']) for row in view.context['grid_rows']
                          for cell in row['cells'] if cell.get('transfer_focused')],
                         [('13:00', 'Saturday'), ('14:00', 'Saturday')])
        self.assertNotContains(view, f'data-transfer-details="{detail}"')
        self.assertRegex(view.content.decode(), r'<button[^>]+cu-transfer-focused[^>]+\bdisabled\b')
        self.client.force_login(self.admin)
        destination_popup = self.client.get(reverse('class_utilization'), {
            'room': destination, 'date': next_saturday.isoformat(), 'timetable_popup': '1',
            'include_weekends': '1',
        })
        self.assertContains(destination_popup, f'data-transfer-details="{detail}"')
        self.client.force_login(self.hospitality)
        history = self.client.get(reverse('room_transfer_history'))
        self.assertContains(history, '13:00–14:30')
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            response = self.client.post(reverse('withdraw_booked_room_transfer', args=(group.pk, booking.pk)))
        self.assertEqual(response.status_code, 200, response.content)
        booking.refresh_from_db()
        self.assertEqual((booking.room_key, booking.booking_date, booking.from_time, booking.to_time),
                         (source, self.day, time(12), time(13)))
        self.assertEqual(ClassroomBooking.objects.count(), 1)
        self.assertNotContains(self.client.get(reverse('class_utilization'), {
            'room': source, 'date': self.day.isoformat(), 'timetable_popup': '1',
        }), f'data-transfer-details="{detail}"')

    def test_destination_timetable_includes_extended_hours_and_restricts_access(self):
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        periods = []
        for start, end in ((time(7), time(8)), (time(23), time(23, 50))):
            booking = ClassroomBooking.objects.create(
                booked_by=self.faculty, campus_code='VSP', building_name='LIB', room_code='201',
                room_key=destination, semester_flag=self.term, booking_date=self.day,
                from_time=start, to_time=end, status='confirmed', title='Extra class',
            )
            periods.append({
                'booking_id': booking.pk, 'date': self.day.isoformat(), 'start': start.isoformat(),
                'end': end.isoformat(), 'subject_code': 'CS101', 'subject': 'Networks',
                'faculty': 'Faculty Example', 'faculty_id': self.faculty.emp_id,
                'from_room': source, 'to_room': destination, 'original': 'Room 101', 'destination': 'Room 201',
            })
        group = ClassroomTransferRequest.objects.create(
            status='completed', transfer_type='immediate', effective_date=self.day, end_date=self.day,
            data={'booking_sessions': periods}, initiated_by=self.admin,
        )
        url = reverse('room_transfer_destination_timetable', args=('booking', group.pk))
        params = {'booking': periods[0]['booking_id']}
        self.client.force_login(self.admin)
        view = self.client.get(url, params)
        self.assertEqual(view.status_code, 200)
        self.assertEqual([(row['start_time'], cell['day']) for row in view.context['grid_rows']
                          for cell in row['cells'] if cell['transfer_focused']],
                         [('07:00', 'Monday'), ('23:00', 'Monday')])
        outsider = User.objects.create_user(username='other-campus', campus='HYD')
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(url, params).status_code, 404)

    def test_running_transfer_enforces_capacity_and_updates_the_daily_room(self):
        endpoint = reverse('running_classroom_transfer')
        history = reverse('room_transfer_history')
        source_room = 'VSP|ICT|101'
        destination_room = 'VSP|LIB|201'
        RoomMaster.objects.using('GITAM').filter(pk=1).update(capacity=40)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3, 4, 5)).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').filter(pk=3).update(
            weekday='Tuesday', subject_code='CS202', subject_name='Other class',
        )
        master = TimeTableMaster.objects.using('GITAM').order_by('pk')
        before = list(master.values())
        self.client.force_login(self.faculty)
        self.assertEqual(self.client.get(endpoint).status_code, 403)
        self.assertEqual(self.client.get(history).status_code, 403)
        entry = reverse('classroom_transfer')
        self.assertEqual(self.client.get(entry).status_code, 403)
        self.client.force_login(self.admin)
        landing = self.client.get(entry, follow=True)
        self.assertRedirects(landing, reverse('class_utilization') + '?transfer=running')
        self.assertContains(landing, 'id="running-transfer"', count=1)
        sidebar = landing.content.decode().split('class="admin-booking-children"', 1)[1].split('</ul>', 1)[0]
        self.assertLess(sidebar.index('Manage Maintenance'), sidebar.index('Transfer History'))
        self.assertIn(f'href="{history}"', sidebar)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        self.assertEqual(csrf_client.post(endpoint, {}, content_type='application/json').status_code, 403)
        action = render_to_string('workspace/classroom_actions.html', {'booking_role': 'ADMIN'})
        self.assertIn('Set Maintenance', action)
        self.assertNotIn('Transfer History', action)
        self.assertNotIn('Set Room Transfer', action)
        for user_role in ('ADMIN', 'HOSPITALITY'):
            floor_actions = render_to_string('workspace/classroom_actions.html', {
                'booking_role': user_role, 'floor_picker': True,
            })
            self.assertIn('Set Room Transfer', floor_actions)
            self.assertNotIn('Transfer History', floor_actions)

        for manager, user_role in ((self.admin, 'ADMIN'), (self.hospitality, 'HOSPITALITY')):
            with self.subTest(role=user_role), patch('workspace.running_transfer.local_now',
                                                     return_value=datetime.combine(self.day, time(10, 20))):
                self.client.force_login(manager)
                popup = self.client.get(reverse('class_utilization'), {
                    'room': source_room, 'date': self.day.isoformat(), 'timetable_popup': '1',
                })
                self.assertContains(popup, f'data-running-transfer="{source_room}"')
                self.assertNotContains(popup, f'href="{history}" target="_top"')
                self.assertContains(popup, 'id="running-transfer"', count=1)
                self.assertContains(popup, 'Room too small')
                sources = self.client.get(endpoint, {'room': source_room}).json()['sources']
                self.assertEqual(len(sources), 1)
                source = sources[0]
                self.assertEqual((source['subject_code'], source['capacity']), ('CS101', 40))
                rooms = self.client.get(endpoint, {'source': source['key']}).json()['rooms']
                self.assertEqual([room['key'] for room in rooms], [destination_room])
                payload = {'source': source['key'], 'date': self.day.isoformat(), 'from_room': source_room,
                           'room': destination_room, 'reason': 'Other', 'student_count': 42}
                self.assertEqual(self.client.post(endpoint, payload, content_type='application/json').status_code, 400)
                payload.update(reason='Room too small', remarks='Moved for seating')
                self.assertEqual(self.client.post(endpoint, {**payload, 'student_count': 61},
                                                  content_type='application/json').status_code, 400)
                self.assertEqual(self.client.post(endpoint, {**payload, 'room': 'VSP|LIB|202'},
                                                  content_type='application/json').status_code, 400)
                with patch('workspace.running_transfer.ClassroomTransfer.objects.create', side_effect=DatabaseError):
                    self.assertEqual(self.client.post(endpoint, payload, content_type='application/json').status_code, 409)
                self.assertFalse(ClassroomTransfer.objects.exists())
                response = self.client.post(endpoint, payload, content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.client.post(endpoint, payload, content_type='application/json').status_code, 400)
                transfer = ClassroomTransfer.objects.get()
                self.assertEqual((transfer.transferred_by, transfer.transferred_by_role), (manager, user_role))
                self.assertEqual((transfer.purpose, transfer.remarks), ('Room too small', 'Moved for seating'))
                self.assertEqual(list(master.values()), before)
                for key in (source_room, destination_room):
                    room = self.client.get(reverse('class_utilization'), {
                        'room': key, 'date': self.day.isoformat(), 'timetable_popup': '1',
                    })
                    self.assertContains(room, 'data-subject-code="CS101"')
                    self.assertEqual(b'cu-transfer-out' in room.content, key == source_room)
                for _ in range(2):
                    log = self.client.get(history, {'role': user_role, 'subject': 'CS101'})
                    self.assertContains(log, 'Moved for seating')
                    self.assertContains(log, 'Room too small')
                transfer.delete()

    def test_admin_actions_can_transfer_and_withdraw_a_room(self):
        source, destination = 'VSP|ICT|101', 'VSP|LIB|201'
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        now = datetime.combine(self.day, time(8))
        self.client.force_login(self.admin)
        popup = self.client.get(reverse('class_utilization'), {
            'room': source, 'date': self.day.isoformat(), 'timetable_popup': '1',
        })
        self.assertContains(popup, f'data-running-transfer="{source}"')
        self.assertContains(popup, 'Set Maintenance')
        _, rooms, aliases = cu._load_room_catalog()
        row = next(row for row in cu._load_timetable(self.term, rooms, aliases, room_key=source) if row['id'] == 1)
        with patch('workspace.running_transfer.local_now', return_value=now):
            saved = self.client.post(reverse('running_classroom_transfer') + '?selection=1', {
                'action': 'save', 'flow': 'timetable', 'room': destination, 'reason': 'Faculty request',
                'selected': [{'room': source, 'key': f'{self.day}:{cu.exact_transfer_key(row)}'}],
                'student_count': 30,
            }, content_type='application/json')
        self.assertEqual(saved.status_code, 200, saved.content)
        transfer = ClassroomTransfer.objects.get()
        self.assertEqual(transfer.transferred_by_role, 'ADMIN')
        withdraw = reverse('withdraw_room_transfer', args=('occurrence', transfer.pk))
        with patch('workspace.room_transfer_history.local_now', return_value=now):
            self.assertContains(self.client.get(reverse('room_transfer_details', args=('occurrence', transfer.pk))),
                                'Withdraw Transfer')
            response = self.client.post(withdraw)
        self.assertEqual(response.status_code, 200, response.content)
        transfer.refresh_from_db()
        self.assertEqual(transfer.withdrawn_by, self.admin)

    def test_faculty_timeline_transfers_only_the_selected_employee_and_subject(self):
        endpoint = reverse('running_classroom_transfer')
        timetable = TimeTableMaster.objects.using('GITAM')
        timetable.filter(pk=1).update(empname='Faculty Example')
        timetable.filter(pk=2).update(subject_name='Networks', subject_code='CS101')
        timetable.filter(pk=3).update(subject_name='Algorithms', subject_code='CS405')
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        self.client.force_login(self.hospitality)
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            for term in ('Faculty Example', self.faculty.emp_id):
                response = self.client.get(endpoint, {'employee_search': term})
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual([entry['id'] for entry in response.json()['employees']], [self.faculty.emp_id])
            employee = self.client.get(endpoint, {'employee': self.faculty.emp_id}).json()
            self.assertEqual(employee['faculty']['email'], self.faculty.email)
            subjects = {entry['code']: entry['id'] for entry in employee['subjects']}
            self.assertEqual(set(subjects), {'CS101', 'CS405'})
            entries = self.client.get(endpoint, {
                'employee': self.faculty.emp_id, 'subject': subjects['CS101'],
            }).json()['classes']
            self.assertEqual([(entry['timetable_id'], entry['running']) for entry in entries], [(1, True)])
            selected = entries[0]
            available = self.client.get(endpoint, {'source': selected['key']}).json()['rooms']
            self.assertIn('VSP|LIB|201', {room['key'] for room in available})
            response = self.client.post(endpoint, {
                'source': selected['key'], 'date': self.day.isoformat(), 'from_room': selected['room'],
                'room': 'VSP|LIB|201', 'reason': 'Faculty request', 'student_count': 30,
            }, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(ClassroomTransfer.objects.get().master_timetable_id, 1)

    def test_destination_daily_schedule_marks_transfer_and_actual_gaps(self):
        endpoint = reverse('running_classroom_transfer')
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').create(
            pk=10, campus_code='VSP', weekday='Monday', from_time=time(11), to_time=time(11, 50),
            room_number='201', building_name='LIB', empid=self.faculty.emp_id, empname='Faculty Example',
            subject_name='Algorithms', subject_code='CS405', sem_flag=self.term, status_flag='A',
            section='C',
        )
        self.client.force_login(self.hospitality)
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            source = self.client.get(endpoint, {'room': 'VSP|ICT|101'}).json()['sources'][0]
            response = self.client.get(endpoint, {'source': source['key'], 'destination': 'VSP|LIB|201'})
            self.assertEqual(self.client.get(endpoint, {
                'source': source['key'], 'destination': 'VSP|LIB|203',
            }).status_code, 400)
        self.assertEqual(response.status_code, 200, response.content)
        slots = response.json()['slots']
        self.assertEqual([(slot['start'], slot['end'], slot['entries'][0]['status']) for slot in slots], [
            ('08:00', '10:00', 'Available'), ('10:00', '11:00', 'Selected Transfer'),
            ('11:00', '11:50', 'Scheduled'), ('11:50', '16:00', 'Available'),
        ])
        self.assertEqual(slots[2]['entries'][0]['subject'], 'CS405 – Algorithms')
        self.assertEqual(slots[2]['entries'][0]['class_label'], 'Section C')
        self.assertFalse(ClassroomTransfer.objects.exists())

    def duration_source(self, **params):
        endpoint = reverse('running_classroom_transfer')
        source = self.client.get(endpoint, {'room': 'VSP|ICT|101'}).json()['sources']
        source = next(row for row in source if row['timetable_id'] == 1)
        payload = {'source': source['key'], 'date': self.day.isoformat(), 'from_room': source['room'],
                   'room': 'VSP|LIB|201', 'reason': 'Faculty request', 'student_count': 30, **params}
        response = self.client.get(endpoint, {'source': source['key'], **params})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        payload['sessions'] = [f'{row["date"]}:{row["key"]}' for row in data['plan']['sessions']]
        return endpoint, payload, data

    def test_two_hour_class_preserves_complete_duration_and_leaves_other_section(self):
        self.client.force_login(self.hospitality)
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').filter(pk=1).update(to_time=time(12))
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            endpoint, data, preview = self.duration_source()
            self.assertEqual(preview['plan']['sessions'][0]['end'], '12:00:00')
            result = self.client.post(endpoint, data, content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        moved = ClassroomTransfer.objects.get()
        self.assertEqual((moved.master_timetable_id, moved.from_time, moved.to_time), (1, time(10), time(12)))
        _, rooms, aliases = cu._load_room_catalog()
        effective = {row['id']: row['room_key'] for row in cu._load_timetable(
            self.term, rooms, aliases, week_start=self.day,
        )}
        self.assertEqual((effective[1], effective[3]), ('VSP|LIB|201', 'VSP|ICT|101'))

    def test_extended_transfer_reserves_the_gap_without_changing_class_times(self):
        self.client.force_login(self.hospitality)
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            endpoint, data, preview = self.duration_source(
                scope='hours', start_date=self.day.isoformat(), start_time='10:00', end_time='14:00',
            )
            self.assertEqual(preview['plan']['window'], ['10:00', '14:00'])
            timetable = self.client.get(endpoint, {
                **{key: data[key] for key in ('source', 'scope', 'start_date', 'start_time', 'end_time')},
                'destination': data['room'],
            }).json()['days'][0]['slots']
            self.assertTrue(any((row['start'], row['end'], row['entries'][0]['status']) ==
                                ('10:00', '14:00', 'Selected Transfer') for row in timetable))
            result = self.client.post(endpoint, data, content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        moved = ClassroomTransfer.objects.get()
        self.assertEqual((moved.from_time, moved.to_time, moved.reserved_until), (time(10), time(11), time(14)))
        _, rooms, aliases = cu._load_room_catalog()
        overlay = cu._load_timetable(self.term, rooms, aliases, week_start=self.day)
        self.assertTrue(any(row.get('room_transfer_hold') and row['exact_start'] == '11:00:00'
                            and row['exact_end'] == '14:00:00' for row in overlay))
        with self.assertRaisesMessage(ValueError, 'A scheduled class occupies'):
            slot({'room_key': data['room'], 'booking_date': self.day.isoformat(),
                  'from_time': '12:00', 'to_time': '13:00'})
        self.assertContains(self.client.get(reverse('room_transfer_history')), 'Multiple hours')

    def test_day_week_and_custom_range_match_the_selected_class_and_block_conflicts(self):
        self.client.force_login(self.hospitality)
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 4)).update(capacity=60)
        for pk, weekday, begin, finish, code, room, building in (
            (10, 'Monday', time(13), time(14), 'CS101', '101', 'ICT'),
            (11, 'Wednesday', time(10), time(11), 'CS101', '101', 'ICT'),
            (12, 'Wednesday', time(10), time(11), 'CS888', '203', 'LIB'),
        ):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code='VSP', weekday=weekday, from_time=begin, to_time=finish,
                room_number=room, building_name=building, empid=self.faculty.emp_id, section='A',
                subject_name='Networks' if code == 'CS101' else 'Other subject', subject_code=code,
                sem_flag=self.term, status_flag='A',
            )
        week_start = self.day + timedelta(days=7)
        wednesday = week_start + timedelta(days=2)
        maintenance = ClassroomMaintenance.objects.create(
            scope='room', campus='VSP', building_key='VSP|LIB', building_name='LIB',
            start_date=wednesday, end_date=wednesday, duration='short',
        )
        ClassroomMaintenanceRoom.objects.create(maintenance=maintenance, room_key='VSP|LIB|201')
        ClassroomMaintenanceWindow.objects.create(
            maintenance=maintenance, date=wednesday, start=time(10, 15), end=time(10, 45),
        )
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            endpoint, payload, daily = self.duration_source(scope='day', start_date=self.day.isoformat())
            self.assertEqual([item['timetable_id'] for item in daily['plan']['sessions']], [1, 10])
            result = self.client.post(endpoint, payload, content_type='application/json')
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(list(ClassroomTransfer.objects.values_list('master_timetable_id', flat=True).order_by('master_timetable_id')),
                             [1, 10])
            ClassroomTransfer.objects.all().delete()
            endpoint, payload, weekly = self.duration_source(
                scope='range', start_date=week_start.isoformat(), end_date=(week_start + timedelta(days=6)).isoformat(),
            )
            self.assertEqual(weekly['plan']['label'], 'Entire week')
            self.assertEqual([item['timetable_id'] for item in weekly['plan']['sessions']], [1, 10, 11])
            available = {room['key'] for room in weekly['rooms']}
            self.assertNotIn('VSP|LIB|201', available)
            self.assertNotIn('VSP|LIB|203', available)
            result = self.client.post(endpoint, payload, content_type='application/json')
            self.assertContains(result, 'Under maintenance', status_code=400)
            self.assertIn('10:00–11:00', result.json()['error'])
            query = {key: payload[key] for key in ('source', 'scope', 'start_date', 'end_date')}
            occupied = self.client.get(endpoint, {**query, 'destination': 'VSP|LIB|203'})
            self.assertContains(occupied, 'Occupied', status_code=400)
            maintenance.state = 'cancelled'
            maintenance.save(update_fields=['state'])
            preview = self.client.get(endpoint, {**query, 'destination': payload['room']})
            self.assertEqual(len(preview.json()['days']), 7)
            original_create = ClassroomTransfer.objects.create
            with patch('workspace.running_transfer.ClassroomTransfer.objects.create') as create:
                def fail_second_session(**fields):
                    if create.call_count == 2:
                        raise DatabaseError('Simulated second-session failure')
                    return original_create(**fields)

                create.side_effect = fail_second_session
                failure = self.client.post(endpoint, payload, content_type='application/json')
            self.assertEqual(failure.status_code, 409)
            self.assertFalse(ClassroomTransfer.objects.exists())
            result = self.client.post(endpoint, payload, content_type='application/json')
            self.assertEqual(result.status_code, 200, result.content)
            custom_day = week_start + timedelta(days=7)
            endpoint, payload, custom = self.duration_source(
                scope='range', start_date=custom_day.isoformat(), end_date=(custom_day + timedelta(days=1)).isoformat(),
            )
            self.assertEqual(custom['plan']['label'], 'Custom date range')
            self.assertEqual(len(custom['plan']['sessions']), 2)
            result = self.client.post(endpoint, payload, content_type='application/json')
            self.assertEqual(result.status_code, 200, result.content)
        self.assertFalse(TimeTableMaster.objects.using('GITAM').filter(pk__in=(1, 10, 11)).exclude(room_number='101').exists())
        _, rooms, aliases = cu._load_room_catalog()
        for day, expected in ((self.day, 'VSP|ICT|101'), (week_start, 'VSP|LIB|201')):
            effective = cu._load_timetable(self.term, rooms, aliases, week_start=day)
            self.assertEqual(next(row['room_key'] for row in effective if row['id'] == 1), expected)
        self.assertContains(self.client.get(reverse('room_transfer_history')), 'Entire week')

    def test_destination_filter_catalog_uses_campus_buildings_and_floors(self):
        endpoint = reverse('running_classroom_transfer')
        RoomMaster.objects.using('GITAM').filter(pk__in=(2, 3, 4, 5)).update(capacity=60)
        RoomMaster.objects.using('GITAM').filter(pk=3).update(floor_code='2')
        RoomMaster.objects.using('GITAM').filter(pk=4).update(floor_code='3')
        RoomMaster.objects.using('GITAM').create(
            pk=6, campus_code='VSP', building_code='SCI', building_name='Science Block',
            room_code='402', floor_code='4', capacity=50, current_status='A',
            room_category='Class Room', is_active=True,
        )
        self.client.force_login(self.hospitality)
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            sources = self.client.get(endpoint, {'room': 'VSP|ICT|101'}).json()['sources']
            response = self.client.get(endpoint, {'source': sources[0]['key']})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        floors = {item['key']: item['floors'] for item in data['room_filters']}
        self.assertEqual(floors['VSP|LIB'], ['1', '2', '3'])
        self.assertEqual(floors['VSP|SCI'], ['4'])
        self.assertNotIn('BLR|MAIN', floors)
        self.assertEqual({(room['building'], room['floor'], room['code']) for room in data['rooms']},
                         {('VSP|LIB', '1', '201'), ('VSP|SCI', '4', '402')})

    def test_running_transfer_lists_only_the_hospitality_campus(self):
        endpoint = reverse('running_classroom_transfer')
        RoomMaster.objects.using('GITAM').create(
            pk=6, campus_code='HYD', building_code='MAIN', building_name='MAIN',
            room_code='101', floor_code='1', room_category='Class Room', is_active=True,
        )
        for pk, campus in ((10, 'BLR'), (11, 'HYD')):
            TimeTableMaster.objects.using('GITAM').create(
                pk=pk, campus_code=campus, weekday='Monday', from_time=time(10), to_time=time(11),
                room_number='101', building_name='MAIN', empid=self.faculty.emp_id,
                subject_name='Networks', subject_code=f'CS{pk}', sem_flag=self.term, status_flag='A',
            )
        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            self.client.force_login(self.admin)
            sources = self.client.get(endpoint).json()['sources']
            self.assertEqual({row['room'].split('|')[0] for row in sources}, {'VSP', 'HYD', 'BLR'})
            outside = next(row for row in sources if row['room'].startswith('BLR|'))
            self.client.force_login(self.hospitality)
            self.assertEqual(self.client.get(endpoint, {'room': outside['room']}).json()['sources'], [])
            self.assertEqual(self.client.get(endpoint, {'source': outside['key']}).status_code, 400)
            response = self.client.post(endpoint, {
                'source': outside['key'], 'date': self.day.isoformat(), 'from_room': outside['room'],
                'room': 'VSP|LIB|201', 'reason': 'Faculty request', 'student_count': 30,
            }, content_type='application/json')
            self.assertEqual(response.status_code, 400)
            self.assertFalse(ClassroomTransfer.objects.exists())
            for campus, code in (('Vizag', 'VSP'), ('Hyderabad', 'HYD'), ('Bengaluru', 'BLR')):
                User.objects.filter(pk=self.hospitality.pk).update(campus=campus)
                sources = self.client.get(endpoint).json()['sources']
                self.assertEqual({row['room'].split('|')[0] for row in sources}, {code})

    def test_simultaneous_running_transfers_cannot_claim_the_same_destination(self):
        endpoint = reverse('running_classroom_transfer')
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=60)
        TimeTableMaster.objects.using('GITAM').filter(pk=3).update(weekday='Tuesday')
        barrier = Barrier(2)
        clients = [Client(), Client()]
        for client, manager in zip(clients, (self.admin, self.hospitality)):
            client.force_login(manager)

        def attempt(client, source):
            try:
                barrier.wait(timeout=10)
                return client.post(endpoint, {
                    'source': source['key'], 'date': self.day.isoformat(), 'from_room': source['room'],
                    'room': 'VSP|LIB|201', 'reason': 'Faculty request', 'student_count': 30,
                }, content_type='application/json').status_code
            finally:
                connections.close_all()

        with patch('workspace.running_transfer.local_now', return_value=datetime.combine(self.day, time(10, 20))):
            sources = clients[0].get(endpoint).json()['sources']
            self.assertEqual(len(sources), 2)
            with ThreadPoolExecutor(max_workers=2) as workers:
                outcomes = list(workers.map(attempt, clients, sources))
        self.assertEqual(outcomes.count(200), 1, outcomes)
        self.assertTrue(all(status in (200, 400, 409) for status in outcomes), outcomes)
        self.assertEqual(ClassroomTransfer.objects.filter(destination_room_key='VSP|LIB|201').count(), 1)

    def test_confirm_rechecks_new_bookings_and_rejects_unauthorized_users(self):
        self.client.force_login(self.faculty)
        self.assertEqual(self.timetable(self.day).status_code, 403)
        search = reverse('classroom_transfer_faculty')
        self.assertEqual(self.client.get(search, {'q': 'staff'}).status_code, 403)
        self.client.force_login(self.admin)
        for query in ('sta', 'taf'):
            self.assertEqual(self.client.get(search, {'q': query}).json()['results'], [
                {'id': self.faculty.emp_id, 'name': self.faculty.emp_id},
            ])
        subject, token = self.select_occurrence()
        previous = self.timetable(self.day - timedelta(days=7), subject=subject).json()
        self.assertFalse(previous['has_available_slots'])
        self.assertNotIn('data-transfer-class', previous['timetable'])
        ClassroomBooking.objects.create(
            room_key='VSP|LIB|201', campus_code='VSP', building_name='LIB', room_code='201',
            semester_flag=self.term, booking_date=self.day, from_time=time(10, 30), to_time=time(11),
            booked_by=self.faculty, title='Existing booking', purpose='Existing booking', status='confirmed',
        )
        grid = self.timetable(self.day, subject=subject).json()
        self.assertFalse(grid['has_available_slots'])
        self.assertNotIn('data-transfer-class', grid['timetable'])
        preview = self.client.get(reverse('classroom_transfer_occurrence'), {
            'class': token, 'room': 'VSP|LIB|201',
        }).json()
        self.assertEqual([room['state'] for room in preview['rooms']], ['Occupied'])
        result = self.submit(token)
        self.assertEqual(result.status_code, 400)
        self.assertIn('no longer available', result.json()['error'])
        self.assertFalse(ClassroomTransfer.objects.exists())
        self.assertEqual(TimeTableMaster.objects.using('GITAM').get(pk=1).room_number, '101')

    def batch(self):
        self.client.force_login(self.admin)
        TimeTableMaster.objects.using('GITAM').create(
            pk=4, campus_code='VSP', weekday='Wednesday', from_time=time(10), to_time=time(11),
            room_number='101', building_name='ICT', empid=self.faculty.emp_id, empname='Faculty',
            subject_name='Networks', subject_code='CS101', sem_flag=self.term, status_flag='A',
        )
        subject = self.timetable(self.day).json()['subjects'][0]['value']
        slots = self.timetable(self.day, subject=subject).json()['slots']
        self.assertEqual(len(slots), 2)
        return {'empid': self.faculty.emp_id, 'subject': subject, 'slots': [slot['transfer_token'] for slot in slots],
                'type': 'temporary', 'effective': self.day.isoformat(),
                'end': (self.day + timedelta(days=9)).isoformat(), 'reason': 'Classroom Maintenance',
                'room': 'VSP|LIB|201'}

    def request_action(self, action, data):
        return self.client.post(reverse('classroom_transfer_request'), {**data, 'action': action},
                                content_type='application/json')

    def test_draft_review_and_temporary_transfer_for_multiple_weeks(self):
        data = self.batch()
        rooms = {room['key']: room for room in self.request_action('rooms', data).json()['rooms']}
        self.assertEqual(rooms['VSP|LIB|201']['state'], 'Available')
        self.assertEqual(rooms['VSP|LIB|202']['state'], 'Under maintenance')
        self.assertEqual(rooms['VSP|LIB|203']['state'], 'Partially available')
        self.assertEqual(rooms['VSP|LIB|203']['available_periods'], 1)
        self.assertEqual(self.request_action('review', {**data, 'room': 'VSP|LIB|203'}).status_code, 400)
        ClassroomBooking.objects.create(
            room_key='VSP|LIB|203', campus_code='VSP', building_name='LIB', room_code='203',
            semester_flag=self.term, booking_date=self.day + timedelta(days=2), from_time=time(10),
            to_time=time(11), booked_by=self.faculty, title='Existing booking',
            purpose='Existing booking', status='confirmed',
        )
        rooms = {room['key']: room for room in self.request_action('rooms', data).json()['rooms']}
        self.assertEqual(rooms['VSP|LIB|203']['state'], 'Booked')
        saved = self.request_action('draft', data)
        self.assertEqual(saved.status_code, 200)
        data['id'] = saved.json()['id']
        self.assertFalse(ClassroomTransfer.objects.exists())
        review = self.request_action('review', data)
        self.assertEqual(review.status_code, 200, review.content)
        self.assertEqual(review.json()['period_count'], 4)
        self.assertFalse(ClassroomTransfer.objects.exists())
        response = self.request_action('confirm', data)
        self.assertEqual(response.status_code, 200, response.content)
        request = ClassroomTransferRequest.objects.get()
        self.assertEqual(request.status, 'completed')
        self.assertEqual(request.occurrences.count(), 4)
        dashboard = self.client.get(reverse('scheduled_classroom_transfer'), {'status': 'completed', 'q': f'RT-{request.pk:06d}'})
        self.assertContains(dashboard, 'Manage faculty classroom transfers and timetable allocations.')
        self.assertEqual(dashboard.context['records'].paginator.count, 1)
        self.assertEqual(dashboard.context['analytics']['temporary'], 1)
        self.assertContains(dashboard, 'Transfers by campus')
        self.assertContains(dashboard, 'Monthly transfer trends')
        self.assertContains(dashboard, '<meter', count=15)
        for panel in ('wizard', 'drafts', 'history', 'analytics'):
            self.assertContains(dashboard, f'aria-controls="rt-{panel}"')
        self.assertEqual(self.request_action('confirm', data).status_code, 400)
        with patch('workspace.classroom_transfer.local_now', return_value=datetime.combine(self.day + timedelta(days=10), time(8))):
            self.assertContains(self.client.get(reverse('scheduled_classroom_transfer')), 'Expired')
        request.refresh_from_db()
        self.assertEqual(request.status, 'expired')

    def test_manage_transfer_rechecks_edits_and_restores_only_when_safe(self):
        data = self.batch()
        review = self.request_action('review', data)
        self.assertEqual(review.status_code, 200, review.content)
        data['id'] = review.json()['id']
        confirmation = self.request_action('confirm', data)
        self.assertEqual(confirmation.status_code, 200, confirmation.content)
        record = ClassroomTransferRequest.objects.get(pk=data['id'])
        original_ids = list(record.occurrences.values_list('pk', flat=True))

        self.client.force_login(self.faculty)
        self.assertEqual(self.client.get(reverse('manage_classroom_transfers')).status_code, 403)
        self.client.force_login(self.hospitality)
        manage = self.client.get(reverse('manage_classroom_transfers'), {'status': 'scheduled'})
        self.assertContains(manage, 'Reschedule')
        self.assertEqual(manage.context['transfer_totals']['scheduled'], 1)
        schedule = self.timetable(self.day, subject=data['subject'], edit=record.pk, workflow='1').json()
        self.assertEqual(schedule['slots'][0]['source']['room_code'], '101')

        replacement = {**data, 'room': 'BLR|MAIN|101', 'modification_reason': 'Move to another campus'}
        preview = self.request_action('review_edit', replacement)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual(list(record.occurrences.values_list('pk', flat=True)), original_ids)
        replacement['edit_review'] = preview.json()['edit_review']
        self.assertEqual(self.request_action('edit', {**replacement, 'remarks': 'Unreviewed'}).status_code, 400)
        updated = self.request_action('edit', replacement)
        self.assertEqual(updated.status_code, 200, updated.content)
        record.refresh_from_db()
        self.assertEqual(record.initiated_by, self.admin)
        self.assertEqual(record.campus, 'BLR')
        self.assertEqual(set(record.occurrences.values_list('destination_room_key', flat=True)), {'BLR|MAIN|101'})
        self.assertEqual(record.audit[-1]['user_id'], self.hospitality.pk)
        self.assertEqual(len(record.audit[-1]['before']['periods']), 4)
        self.assertEqual(self.request_action('edit', replacement).status_code, 400)

        booking = ClassroomBooking.objects.create(
            room_key='VSP|ICT|101', campus_code='VSP', building_name='ICT', room_code='101',
            semester_flag=self.term, booking_date=self.day, from_time=time(10), to_time=time(11),
            booked_by=self.faculty, title='New booking', purpose='New booking', status='confirmed',
        )
        cancellation = {'id': record.pk, 'modification_reason': 'Faculty request'}
        blocked = self.request_action('cancel', cancellation)
        self.assertEqual(blocked.status_code, 400, blocked.content)
        self.assertIn('10:00', blocked.json()['error'])
        self.assertEqual(record.occurrences.count(), 4)
        booking.delete()
        record.occurrences.filter(class_date=self.day).update(class_date=self.day - timedelta(days=7))
        cancelled = self.request_action('cancel', cancellation)
        self.assertEqual(cancelled.status_code, 200, cancelled.content)
        record.refresh_from_db()
        self.assertEqual(record.status, 'cancelled')
        self.assertEqual(record.occurrences.count(), 1)
        self.assertEqual(record.audit[-1]['note'], 'Faculty request')
        self.assertEqual(len(record.audit[-1]['before']['periods']), 4)

    def test_partially_booked_destination_moves_only_reviewed_available_periods(self):
        data = {**self.batch(), 'room': 'VSP|LIB|203', 'available_only': True}
        rooms = self.request_action('rooms', {**data, 'check_range': True}).json()['rooms']
        rooms = {room['key']: room for room in rooms}
        self.assertTrue(rooms[data['room']]['can_transfer_available'])
        self.assertTrue(rooms['VSP|LIB|202']['has_maintenance'])
        review = self.request_action('review', data)
        self.assertEqual(review.status_code, 200, review.content)
        self.assertEqual(review.json()['period_count'], 2)
        self.assertEqual(len(review.json()['skipped']), 2)
        data['id'] = review.json()['id']
        booking = ClassroomBooking.objects.create(
            room_key=data['room'], campus_code='VSP', building_name='LIB', room_code='203',
            semester_flag=self.term, booking_date=self.day + timedelta(days=2),
            from_time=time(10), to_time=time(11), booked_by=self.faculty, title='Existing booking',
            purpose='Existing booking', status='confirmed',
        )
        self.assertEqual(self.request_action('confirm', data).status_code, 400)
        self.assertFalse(ClassroomTransfer.objects.exists())
        booking.delete()
        self.assertEqual(self.request_action('review', data).status_code, 200)
        result = self.request_action('confirm', data)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(set(ClassroomTransfer.objects.values_list('class_date', flat=True)),
                         {self.day + timedelta(days=2), self.day + timedelta(days=9)})

    def test_destination_checks_requested_seats(self):
        data = self.batch()
        RoomMaster.objects.using('GITAM').filter(pk=2).update(capacity=20)
        result = self.request_action('rooms', {**data, 'seats': '21'})
        self.assertEqual(result.status_code, 200, result.content)
        rooms = {item['key']: item for item in result.json()['rooms']}
        self.assertEqual(rooms['VSP|LIB|201']['state'], 'Insufficient capacity')
        self.assertEqual(self.request_action('review', {**data, 'seats': '21'}).status_code, 400)

    def test_permanent_move_and_conflict_protection(self):
        data = self.batch()
        data.update(type='permanent', end='')
        reviewed = self.request_action('review', data)
        self.assertEqual(reviewed.status_code, 200, reviewed.content)
        data['id'] = reviewed.json()['id']
        conflict_date = self.day + timedelta(days=9)
        booking = ClassroomBooking.objects.create(
            room_key='VSP|LIB|201', campus_code='VSP', building_name='LIB', room_code='201',
            semester_flag=self.term, booking_date=conflict_date, from_time=time(10), to_time=time(11),
            booked_by=self.faculty, title='Existing booking', purpose='Existing booking', status='confirmed',
        )
        response = self.request_action('confirm', data)
        self.assertContains(response, conflict_date.strftime('%a %d %b %Y'), status_code=400)
        self.assertFalse(ClassroomTransfer.objects.exists())
        self.assertEqual(ClassroomTransferRequest.objects.get().status, 'failed')
        booking.delete()
        self.assertEqual(self.request_action('review', data).status_code, 200)
        self.assertEqual(self.request_action('confirm', data).status_code, 200)
        self.assertGreater(ClassroomTransfer.objects.count(), 20)
        self.assertEqual(set(ClassroomTransfer.objects.values_list('destination_room_key', flat=True)), {'VSP|LIB|201'})
        self.assertFalse(ClassroomTransfer.objects.filter(master_timetable_id=2).exists())

    def test_cancelled_review_and_storage_failure_leave_all_periods_unchanged(self):
        data = self.batch()
        review = self.request_action('review', data)
        data['id'] = review.json()['id']
        self.assertEqual(self.request_action('cancel', data).status_code, 200)
        self.assertEqual(ClassroomTransferRequest.objects.get().status, 'cancelled')
        self.assertFalse(ClassroomTransfer.objects.exists())
        data.pop('id')
        review = self.request_action('review', data)
        data['id'] = review.json()['id']
        manager = ClassroomTransfer.objects
        insert = manager.bulk_create

        def partial_insert(rows):
            insert(rows[:1])
            raise DatabaseError('Storage failure after first insert')

        with patch.object(manager, 'bulk_create', side_effect=partial_insert):
            self.assertEqual(self.request_action('confirm', data).status_code, 409)
        self.assertFalse(ClassroomTransfer.objects.exists())
        self.assertEqual(ClassroomTransferRequest.objects.get(pk=data['id']).status, 'failed')

    def test_expiry_flags_blocked_original_room_and_preserves_changed_master(self):
        data = self.batch()
        review = self.request_action('review', data)
        data['id'] = review.json()['id']
        self.assertEqual(self.request_action('confirm', data).status_code, 200)
        TimeTableMaster.objects.using('GITAM').filter(pk=4).update(from_time=time(11), to_time=time(12))
        RoomMaster.objects.using('GITAM').filter(pk=1).update(current_status='M')
        with patch('workspace.classroom_transfer.local_now',
                   return_value=datetime.combine(self.day + timedelta(days=10), time(8))):
            self.assertContains(self.client.get(reverse('scheduled_classroom_transfer')), 'requires a restoration review')
        record = ClassroomTransferRequest.objects.get()
        self.assertEqual(record.status, 'expired')
        self.assertEqual(len(record.data['restoration_alerts']), 2)
        unresolved = record.occurrences.get(destination_room_key='')
        self.assertEqual(unresolved.class_date, self.day + timedelta(days=14))
        self.assertEqual(TimeTableMaster.objects.using('GITAM').get(pk=4).from_time, time(11))

    def test_invalid_inactive_and_unscheduled_faculty(self):
        self.client.force_login(self.admin)
        path = reverse('classroom_transfer_timetable')
        self.assertContains(self.client.get(path, {'empid': 'UNKNOWN'}), 'No faculty record found.', status_code=400)
        unscheduled = self.client.get(path, {'empid': self.hospitality.emp_id, 'week': self.day.isoformat()})
        self.assertEqual(unscheduled.json()['subjects'], [])
        self.faculty.is_active = False
        self.faculty.save(update_fields=['is_active'])
        self.assertContains(self.timetable(self.day), 'This employee is inactive.', status_code=400)
