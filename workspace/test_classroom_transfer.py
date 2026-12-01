import json
from datetime import date, datetime, time, timedelta
from html import unescape
import re
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth.models import Group
from django.db import DatabaseError, connections
from django.test import TransactionTestCase
from django.urls import reverse

from usermanagement.models import User, UserGroups

from . import class_utilization as cu
from .booking_workflow import slot
from .models import ClassroomBooking, ClassroomBookingLock, ClassroomTransfer, ClassroomTransferRequest, RoomMaster, TimeTableMaster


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
        ClassroomBookingLock.objects.get_or_create(pk=1)
        self.admin = self.make_user('ADMIN')
        self.doi = self.make_user('DOI')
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
        self.client.force_login(self.doi)
        self.assertContains(self.client.get(reverse('classroom_transfer')), 'Transfer History')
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
        self.assertEqual(transfer.transferred_by, self.doi)
        self.assertContains(self.client.get(reverse('classroom_transfer')), 'Maintenance')
        self.assertEqual(TimeTableMaster.objects.using('GITAM').get(pk=1).room_number, '101')
        timetable = self.timetable(self.day, subject=subject).json()['timetable']
        self.assertNotIn('data-transfer-class', timetable)
        self.assertIn('data-transfer-class',
                      self.timetable(self.day + timedelta(days=7), subject=subject).json()['timetable'])
        for room_key, expected in ((transfer.original_room_key, False), (transfer.destination_room_key, True)):
            url = reverse('class_utilization') + '?' + urlencode({
                'room': room_key, 'date': self.day.isoformat(), 'timetable_popup': '1',
            })
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b'data-status="Transferred"' in response.content, expected)
            self.assertEqual(b'data-subject-code="CS101"' in response.content, expected)

        data = {'booking_date': self.day.isoformat(), 'from_time': '10:00', 'to_time': '11:00'}
        slot({**data, 'room_key': transfer.original_room_key})
        with self.assertRaisesMessage(ValueError, 'A scheduled class occupies'):
            slot({**data, 'room_key': transfer.destination_room_key})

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
        dashboard = self.client.get(reverse('classroom_transfer'), {'status': 'completed', 'q': f'RT-{request.pk:06d}'})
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
            self.assertContains(self.client.get(reverse('classroom_transfer')), 'Expired')
        request.refresh_from_db()
        self.assertEqual(request.status, 'expired')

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
            self.assertContains(self.client.get(reverse('classroom_transfer')), 'requires a restoration review')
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
        unscheduled = self.client.get(path, {'empid': self.doi.emp_id, 'week': self.day.isoformat()})
        self.assertEqual(unscheduled.json()['subjects'], [])
        self.faculty.is_active = False
        self.faculty.save(update_fields=['is_active'])
        self.assertContains(self.timetable(self.day), 'This employee is inactive.', status_code=400)
