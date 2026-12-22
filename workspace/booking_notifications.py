"""In-app booking notifications, backed by the existing chronological history."""
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.core.paginator import Paginator
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from usermanagement.models import UserGroups
from .models import ClassroomBookingHistory, ClassroomBookingNotification, ClassroomEmailDelivery
from .booking_workflow import CAMPUS_ALIASES, campus_key


def notify_event(entry):
    booking=entry.booking
    faculty={'Submitted':False,'Edited':False,'Resubmitted':False,'Withdrawn':False,'Amendment Requested':False,'Cancellation Requested':False}.get(entry.action,True)
    roles={
        'Submitted':(), 'Resubmitted':(), 'Edited':(),
        'Withdrawn':('HOD',), 'Approved':('HOD',),
        'Rejected':('HOD',), 'Amendment Requested':('ADMIN',), 'Cancellation Requested':('ADMIN',),
        'Changes Requested':('HOD','HOI'),
    }.get(entry.action,())
    if booking.booking_source == 'hod_request' and entry.action in ('Submitted','Resubmitted'):
        roles = ('HOSPITALITY',)
    if entry.action == 'Confirmed':
        roles = ('HOD',)
    recipients={booking.booked_by_id} if faculty else set()
    for name in roles:
        assignments=UserGroups.objects.filter(group__name=name,is_block=False,is_active=True,user__is_active=True)
        if name=='HOD':
            campus_values = [booking.campus_code]
            canonical = campus_key(booking.campus_code)
            campus_values.extend(alias for alias, key in CAMPUS_ALIASES.items() if key == canonical)
            assignments=assignments.filter(user__campus__in=campus_values,user__dept_code__iexact=booking.requester_department)
            if not booking.campus_code or not booking.requester_department:continue
        elif name=='HOI':
            campus_values = [booking.campus_code]
            canonical = campus_key(booking.campus_code)
            campus_values.extend(alias for alias, key in CAMPUS_ALIASES.items() if key == canonical)
            assignments=assignments.filter(user__campus__in=campus_values)
            if booking.requester_department:
                department = booking.requester_department.strip().casefold()
                assignments=assignments.filter(
                    user__dept_code__iexact=department
                ) if department else assignments
            if not booking.campus_code:continue
        recipients.update(assignments.values_list('user_id',flat=True))
    recipients.discard(entry.performed_by_id)
    ClassroomBookingNotification.objects.bulk_create([ClassroomBookingNotification(recipient_id=user_id,history=entry) for user_id in recipients])


def notification_scope(user):
    from .booking_workflow import visible
    return ClassroomBookingNotification.objects.filter(recipient=user,history__booking__in=visible(user).values('pk')).select_related('history__performed_by','history__booking')


@login_required
@require_GET
def notifications(request):
    qs=notification_scope(request.user)
    rows=[]
    for notice in qs[:30]:
        event=notice.history
        rows.append({'id':notice.pk,'booking_id':event.booking_id,'action':event.action,'actor':event.performed_by.get_full_name() or event.performed_by.username if event.performed_by else 'Former user','created_at':event.created_at.strftime('%d %b %Y %H:%M'),'comment':event.display_details['comments'],'read':notice.read_at is not None,'url':reverse('classroom_requests')+'?booking_id='+str(event.booking_id)})
    return JsonResponse({'unread':qs.filter(read_at__isnull=True).count(),'notifications':rows})


@login_required
@require_POST
def mark_read(request):
    notice_id=request.POST.get('notification_id','')
    if not notice_id.isdigit():return JsonResponse({'error':'Notification not found.'},status=404)
    notice=get_object_or_404(notification_scope(request.user),pk=int(notice_id))
    if notice.read_at is None:
        notice.read_at=timezone.now();notice.save(update_fields=['read_at'])
    return JsonResponse({'message':'Notification marked as read.'})


@login_required
@require_GET
def activity_page(request):
    from datetime import datetime
    from .booking_workflow import role, visible
    from .models import ClassroomMaintenance, ClassroomTransfer, ClassroomTransferRequest

    active_role = role(request.user)
    if active_role not in ('ADMIN', 'HOSPITALITY', 'HOD', 'HOI'):
        return HttpResponseForbidden('Classroom activity requires a classroom management role.')
    booking_events = ClassroomBookingHistory.objects.filter(
        booking__in=visible(request.user).values('pk'),
    ).select_related('booking', 'performed_by')
    events = [{
        'action': event.action, 'role': event.user_role, 'at': event.created_at,
        'actor': event.performed_by,
        'change': f'{event.previous_status_label} to {event.new_status_label}',
        'reason': event.display_details['comments'],
        'location': f'{event.booking.building_name} / {event.booking.room_code}',
        'url': reverse('classroom_requests') + f'?booking_id={event.booking_id}',
    } for event in booking_events]
    if active_role in ('ADMIN', 'HOSPITALITY', 'HOI'):
        for record in ClassroomMaintenance.objects.all().iterator():
            for event in record.history:
                try:
                    at = datetime.fromisoformat(event['at'])
                except (KeyError, TypeError, ValueError):
                    continue
                events.append({
                    'action': f'Maintenance {event.get("action", "").lower()}', 'role': event.get('role'),
                    'at': at, 'actor': event.get('by'), 'actor_id': event.get('actor_id'),
                    'reason': event.get('reason') or ', '.join(record.reasons),
                    'location': f'{record.campus} / {record.building_name} / {", ".join(record.room_codes)}',
                    'url': reverse('classroom_maintenance') + f'?reference={record.pk}',
                })
        for record in ClassroomTransferRequest.objects.filter(confirmed_at__isnull=False).select_related('initiated_by'):
            events.append({
                'action': 'Room transfer confirmed', 'role': record.data.get('transferred_by_role'),
                'actor': record.initiated_by, 'at': record.confirmed_at,
                'reason': record.data.get('reason') or record.data.get('other'),
                'location': record.destination_key or record.campus,
                'url': reverse('room_transfer_history') + f'?open=transfer-group-{record.pk}',
            })
            for audit_event in record.audit:
                if audit_event.get('action') == 'Confirmed' or not audit_event.get('at'):
                    continue
                events.append({
                    'action': f"Room transfer: {audit_event.get('action', '')}",
                    'role': audit_event.get('role'), 'at': datetime.fromisoformat(audit_event['at']),
                    'actor': audit_event.get('by'), 'reason': audit_event.get('note'),
                    'location': record.destination_key or record.campus,
                    'url': reverse('room_transfer_history') + f'?open=transfer-group-{record.pk}',
                })
        for record in ClassroomTransfer.objects.filter(request__isnull=True).exclude(destination_room_key='').select_related('transferred_by'):
            events.append({
                'action': 'Room transfer confirmed', 'role': record.transferred_by_role, 'actor': record.transferred_by,
                'at': record.transferred_at, 'reason': record.purpose,
                'location': f'{record.original_location} to {record.destination_location}',
                'url': reverse('room_transfer_history') + f'?open=transfer-single-{record.pk}',
            })

    def event_time(event):
        at = event['at']
        return (timezone.make_aware(at) if timezone.is_naive(at) else at).timestamp()

    events.sort(key=event_time, reverse=True)
    deliveries = ClassroomEmailDelivery.objects.order_by('-created_at', '-pk')
    if active_role != 'ADMIN':
        deliveries = deliveries.filter(recipient__iexact=request.user.email)
    return render(request, 'workspace/booking_activity.html', {
        'events': Paginator(events, 25).get_page(request.GET.get('page')),
        'deliveries': Paginator(deliveries, 25).get_page(request.GET.get('emails')),
        'is_admin': active_role == 'ADMIN',
    })
