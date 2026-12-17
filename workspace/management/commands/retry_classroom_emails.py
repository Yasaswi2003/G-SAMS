from django.core.management.base import BaseCommand

from workspace.classroom_email import deliver
from workspace.models import ClassroomEmailDelivery


class Command(BaseCommand):
    help = 'Retry failed maintenance and room-transfer email deliveries after SMTP is restored.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=100)

    def handle(self, *args, **options):
        limit = options['limit']
        if limit < 1:
            self.stderr.write('Limit must be greater than zero.')
            return
        deliveries = list(ClassroomEmailDelivery.objects.filter(
            status='failed',
            notification_type__in=('maintenance', 'transfer', 'transfer_withdrawal'),
            last_error__startswith='SMTPServerDisconnected:',
        ).order_by('created_at')[:limit])
        for delivery in deliveries:
            deliver(delivery.pk)
        sent = ClassroomEmailDelivery.objects.filter(
            pk__in=[delivery.pk for delivery in deliveries], status='sent',
        ).count()
        failed = len(deliveries) - sent
        self.stdout.write(f'Retried {len(deliveries)} transfer/maintenance deliveries: {sent} sent, {failed} still failed.')
