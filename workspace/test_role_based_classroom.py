from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from usermanagement.models import User, UserGroups
from .class_utilization import _build_room_catalog, get_current_semester
from .classroom_email import operational_email
from .models import (
    ClassroomBooking,
    ClassroomBookingHistory,
    ClassroomBookingLock,
    ClassroomEmailDelivery,
    ClassroomMaintenance,
)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class RoleBasedClassroomTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = {}
        for name in ('TEACHER', 'HOD', 'HOSPITALITY', 'HOI', 'ADMIN'):
            group, _ = Group.objects.get_or_create(name=name)
            user = User.objects.create_user(username=name.lower(), campus='VSP', dept_code='CSE',
                                            email=f'{name.lower()}@example.com')
            UserGroups.objects.create(user=user, group=group, is_active=True)
            cls.users[name] = user
        ClassroomBookingLock.objects.get_or_create(pk=1)

    def setUp(self):
        day = date.today() + timedelta(days=7)
        catalog = _build_room_catalog([{'campus_code': 'VSP', 'building_code': 'ICT', 'building_name': 'ICT',
                                        'room_code': '101', 'room_number': '101', 'room_name': '101', 'capacity': 40}])
        for name, value in (
            ('workspace.class_utilization._load_room_catalog', catalog),
            ('workspace.class_utilization._load_semester_choices', [get_current_semester(day)]),
            ('workspace.class_utilization._load_timetable', []),
            ('workspace.holidays.closures_on', []),
        ):
            mock = patch(name, return_value=value)
            self.addCleanup(mock.stop)
            mock.start()
        self.payload = {'room_key': 'VSP|ICT|101', 'booking_date': day.isoformat(), 'from_time': '10:00',
                        'to_time': '11:00', 'purpose': 'Lab assessment'}

    def submit(self, role):
        self.client.force_login(self.users[role])
        return self.client.post(reverse('book_classroom'), self.payload)

    def review(self, role, pk, action, **extra):
        self.client.force_login(self.users[role])
        return self.client.post(reverse('review_classroom_booking'), {'booking_id': pk, 'action': action, **extra})

    def test_booking_email_recipient_matrix(self):
        from .classroom_email import queue_booking_email
        from django.template.loader import render_to_string

        booking = ClassroomBooking.objects.create(
            booked_by=self.users['HOD'],
            campus_code='VSP',
            building_name='ICT',
            room_code='101',
            room_key='VSP|ICT|101',
            semester_flag='2026-2027_ODD',
            booking_date=date.today() + timedelta(days=7),
            from_time='10:00',
            to_time='11:00',
            duration_hours=1,
            title='Data Mining',
            purpose='Lab assessment',
            subject_code='CSE',
            subject_name='Data Mining',
            requester_department='CSE',
            requester_campus='VSP',
            status='pending',
            booking_source='hod_request',
        )

        def recipients_for(action, history_id=None, comment=''):
            with patch('workspace.classroom_email.queue_email') as queue:
                queue_booking_email(booking, action, history_id, comment)
                return {call.args[2].casefold() for call in queue.call_args_list}

        submitted = recipients_for('Submitted', 1)
        self.assertIn(self.users['HOSPITALITY'].email, submitted)
        self.assertNotIn(self.users['HOD'].email, submitted)
        self.assertNotIn(self.users['HOI'].email, submitted)

        approved = recipients_for('Approved', 2)
        self.assertIn(self.users['HOD'].email, approved)
        self.assertNotIn(self.users['HOSPITALITY'].email, approved)
        self.assertNotIn(self.users['HOI'].email, approved)

        changes = recipients_for('Changes Requested', 3, 'Change the time')
        self.assertIn(self.users['HOD'].email, changes)
        self.assertIn(self.users['HOI'].email, changes)
        self.assertNotIn(self.users['HOSPITALITY'].email, changes)

        rejected = recipients_for('Rejected', 4, 'Room unavailable')
        self.assertIn(self.users['HOD'].email, rejected)
        self.assertNotIn(self.users['HOI'].email, rejected)

        withdrawn = recipients_for('Withdrawn', 5, 'Schedule cancelled')
        self.assertIn(self.users['HOD'].email, withdrawn)
        self.assertNotIn(self.users['HOI'].email, withdrawn)

        direct = ClassroomBooking.objects.create(
            booked_by=self.users['HOSPITALITY'],
            campus_code='VSP',
            building_name='ICT',
            room_code='101',
            room_key='VSP|ICT|101',
            semester_flag='2026-2027_ODD',
            booking_date=date.today() + timedelta(days=7),
            from_time='10:00',
            to_time='11:00',
            duration_hours=1,
            title='Direct booking',
            purpose='Lab assessment',
            subject_name='Data Mining',
            requester_department='CSE',
            requester_campus='VSP',
            status='confirmed',
            booking_source='hospitality_direct',
        )
        with patch('workspace.classroom_email.queue_email') as queue:
            queue_booking_email(direct, 'Confirmed', 6)
            direct_recipients = {call.args[2].casefold() for call in queue.call_args_list}
        self.assertIn(self.users['HOSPITALITY'].email, direct_recipients)
        self.assertIn(self.users['HOD'].email, direct_recipients)
        self.assertIn(self.users['HOI'].email, direct_recipients)

    def test_booking_email_has_excel_attachment_and_download(self):
        from .classroom_email import queue_booking_email
        from .classroom_email_reports import create_booking_report_link

        booking = ClassroomBooking.objects.create(
            booked_by=self.users['HOD'],
            campus_code='VSP',
            building_name='ICT',
            room_code='101',
            room_key='VSP|ICT|101',
            semester_flag='2026-2027_ODD',
            booking_date=date.today() + timedelta(days=7),
            from_time='10:00',
            to_time='11:00',
            duration_hours=1,
            title='Data Mining',
            purpose='Lab assessment',
            subject_name='Data Mining',
            requester_department='CSE',
            requester_campus='VSP',
            status='confirmed',
            booking_source='hod_request',
        )

        with patch('workspace.classroom_email.queue_email') as queue:
            queue_booking_email(booking, 'Confirmed', 1)
            kwargs = queue.call_args.kwargs
            self.assertIn('attachment', kwargs)
            self.assertEqual(kwargs['attachment']['filename'], 'classroom-booking-1.xlsx')
            self.assertTrue(kwargs['attachment']['content'].startswith(b'PK'))

            html_message = kwargs['html_message']
            self.assertIn('Download Excel', html_message)
            self.assertIn('The class has been booked', html_message)
            self.assertIn('floor', html_message)
            self.assertIn('room', html_message)

        report_url = create_booking_report_link(booking, floor='1')
        token = report_url.rsplit('/', 1)[1]
        response = self.client.get(reverse('classroom_email_report', kwargs={'token': token}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_hod_approval_conflicts_and_rejection(self):
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            first = self.submit('HOD')
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(first.json()['message'], 'Pending HOSPITALITY Approval')
        pk = first.json()['booking_id']
        submitted_recipients = set(ClassroomEmailDelivery.objects.filter(
            event=f'booking:{pk}',
        ).values_list('recipient', flat=True))
        self.assertNotIn(self.users['HOD'].email, submitted_recipients)
        self.assertIn(self.users['HOSPITALITY'].email, submitted_recipients)
        submitted_details = ClassroomEmailDelivery.objects.filter(event=f'booking:{pk}')
        self.assertTrue(all('10:00' in delivery.body and '11:00' in delivery.body for delivery in submitted_details))
        duplicate = self.submit('HOD').json()['booking_id']
        self.client.force_login(self.users['HOSPITALITY'])
        pending_board = self.client.get(reverse('classroom_requests'))
        self.assertContains(pending_board, 'Pending HOSPITALITY Approval')
        self.assertContains(pending_board, 'data-action="approve"', count=2)
        self.assertFalse(ClassroomBooking.objects.get(pk=pk).confirmed_by_id)
        for role in ('TEACHER', 'HOD', 'HOI', 'ADMIN'):
            self.assertEqual(self.review(role, pk, 'approve').status_code, 403)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.review('HOSPITALITY', pk, 'approve').json()['message'], 'Approved')
        approval_history = ClassroomBookingHistory.objects.filter(
            booking_id=pk, action='Approved',
        ).latest('pk')
        approval_delivery = ClassroomEmailDelivery.objects.get(
            event=f'booking:{approval_history.pk}',
            recipient=self.users['HOD'].email,
        )
        self.assertIn('has been approved', approval_delivery.body)
        self.assertIn('10:00', approval_delivery.body)
        self.assertIn('11:00', approval_delivery.body)
        self.assertEqual(self.review('HOSPITALITY', pk, 'approve').status_code, 409)
        self.assertEqual(self.review('HOSPITALITY', duplicate, 'approve').status_code, 400)
        self.assertEqual(self.review('HOSPITALITY', duplicate, 'reject').status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.review('HOSPITALITY', duplicate, 'reject', comment='Room taken').json()['message'], 'Rejected')
        self.client.force_login(self.users['HOD'])
        self.assertContains(self.client.get(reverse('classroom_requests')), 'Room taken')

    def test_direct_booking_and_role_access(self):
        for role in ('TEACHER', 'HOI', 'ADMIN'):
            self.assertEqual(self.submit(role).status_code, 403)
        self.assertEqual(self.submit('HOSPITALITY').json()['message'], 'Confirmed')
        for role in ('HOI', 'ADMIN'):
            self.client.force_login(self.users[role])
            self.assertContains(self.client.get(reverse('classroom_requests')), 'HOSPITALITY Direct Booking')
            self.assertEqual(self.client.get(reverse('classroom_maintenance')).status_code, 200)
            self.assertEqual(self.client.get(reverse('room_transfer_history')).status_code, 200)
            self.assertContains(self.client.get(reverse('booking_activity')),
                                'Email Delivery Log' if role == 'ADMIN' else 'Email Notifications')
            if role == 'HOI':
                self.assertEqual(self.client.post(reverse('schedule_classroom_maintenance'), {}).status_code, 403)
        self.client.force_login(self.users['TEACHER'])
        self.assertEqual(self.client.get(reverse('classroom_requests')).status_code, 403)

    def test_transfer_and_maintenance_email_scope_and_deduplication(self):
        group = Group.objects.get(name='HOD')
        unrelated = User.objects.create_user(username='other-hod', campus='VSP', dept_code='ECE',
                                             email='other-hod@example.com')
        UserGroups.objects.create(user=unrelated, group=group, is_active=True)
        period = {'faculty': 'Faculty Person', 'faculty_id': 'teacher', 'subject': 'Networks',
                  'subject_code': 'CS101', 'date': self.payload['booking_date'], 'start': '10:00', 'end': '11:00',
                  'from_room': 'VSP|ICT|101', 'original': 'VSP / ICT / 101', 'destination': 'VSP / ICT / 102'}
        with self.captureOnCommitCallbacks(execute=True):
            for kind in ('transfer', 'maintenance'):
                for _ in range(2):
                    operational_email(f'{kind}:1', kind, self.users['HOSPITALITY'], 'Equipment repair', [period])
        self.assertEqual(ClassroomEmailDelivery.objects.filter(status='sent').count(), 4)
        self.assertEqual({address for message in mail.outbox for address in message.to},
                         {self.users['HOI'].email, self.users['HOD'].email})
        self.assertTrue(all('Equipment repair' in message.body and 'CS101' in message.body for message in mail.outbox))


    def test_transfer_notifies_assigned_campus_roles_when_department_is_unknown(self):
        UserGroups.objects.filter(user__in=[self.users['HOD'], self.users['HOI']]).update(is_active=False)
        self.users['HOI'].usergroups_set.create(group=Group.objects.get(name='HOD'))
        period = {'date': self.payload['booking_date'], 'start': '10:00', 'end': '11:00',
                  'from_room': 'VSP|ICT|101', 'subject_code': 'CS101'}
        with self.captureOnCommitCallbacks(execute=True):
            operational_email('transfer:unknown', 'transfer', self.users['HOSPITALITY'], 'Room repair', [period])
        self.assertCountEqual([message.to[0] for message in mail.outbox],
                              [self.users['HOD'].email, self.users['HOI'].email])
        self.assertTrue(all(message.body.count('CS101') == 1 for message in mail.outbox))
        for message in mail.outbox:
            self.assertIn('Classroom transfer confirmed', message.alternatives[0].content)
        mail.outbox.clear()
        period.update(original='Room 101', destination='Room 102')
        with self.captureOnCommitCallbacks(execute=True):
            operational_email('transfer_withdrawal:occurrence:1', 'transfer_withdrawal',
                              self.users['HOSPITALITY'], '', [period])
        self.assertCountEqual([message.to[0] for message in mail.outbox],
                              [self.users['HOD'].email, self.users['HOI'].email])
        for message in mail.outbox:
            self.assertIn('Withdrawn', message.subject)
            self.assertIn('Restored classroom: Room 101', message.body)
            self.assertIn('Withdrawn destination: Room 102', message.body)
            self.assertIn('Classroom transfer withdrawn', message.alternatives[0].content)
            self.assertIn('Affected classes (1)', message.alternatives[0].content)

    def test_hospitality_schedules_maintenance_and_blocks_new_bookings(self):
        self.client.force_login(self.users['HOSPITALITY'])
        endpoint = reverse('schedule_classroom_maintenance')
        payload = {
            'action': 'preview', 'scope': 'room', 'room': self.payload['room_key'], 'building': 'VSP|ICT',
            'reasons': ['Electrical Issue'],
            'selections': [{'date': self.payload['booking_date'], 'start': '10:00', 'end': '11:00'}],
        }
        preview = self.client.post(endpoint, payload, content_type='application/json')
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertFalse(ClassroomEmailDelivery.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            saved = self.client.post(endpoint, {**payload, 'action': 'save', 'token': preview.json()['token']},
                                     content_type='application/json')
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(ClassroomMaintenance.objects.get().created_by, self.users['HOSPITALITY'])
        self.assertEqual(mail.outbox[0].to, [self.users['HOI'].email])
        self.assertIn('Electrical Issue', mail.outbox[0].body)
        self.assertEqual(self.submit('HOSPITALITY').status_code, 400)
        self.assertEqual(self.submit('HOD').status_code, 400)

    def test_admin_can_schedule_maintenance(self):
        admin = self.users['ADMIN']
        self.client.force_login(admin)
        endpoint = reverse('schedule_classroom_maintenance')
        payload = {
            'action': 'preview', 'scope': 'room', 'room': self.payload['room_key'], 'building': 'VSP|ICT',
            'reasons': ['Electrical Issue'],
            'selections': [{'date': self.payload['booking_date'], 'start': '10:00', 'end': '11:00'}],
        }
        preview = self.client.post(endpoint, payload, content_type='application/json')
        self.assertEqual(preview.status_code, 200, preview.content)
        with self.captureOnCommitCallbacks(execute=True):
            saved = self.client.post(endpoint, {**payload, 'action': 'save', 'token': preview.json()['token']},
                                     content_type='application/json')
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(ClassroomMaintenance.objects.get().created_by, admin)
        self.assertIn('confirmed by Admin', mail.outbox[0].body)
