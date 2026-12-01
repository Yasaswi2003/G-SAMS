from django.core.management.base import BaseCommand

from workspace.classroom_maintenance import local_now
from workspace.classroom_transfer_requests import reconcile_expired


class Command(BaseCommand):
    help = 'Reconcile temporary classroom transfers after their end date.'

    def handle(self, *args, **options):
        reconcile_expired(local_now().date())
