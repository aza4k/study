from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from core import payme
from core.models import PaymeOrder


class Command(BaseCommand):
    help = "Finishes Payme payments whose result the site never received; --refunds also picks up refunds."

    def add_arguments(self, parser):
        parser.add_argument('--refunds', action='store_true', help='re-check orders paid in the last 30 days')

    def handle(self, *args, refunds=False, **options):
        if not payme.configured():
            return
        now = timezone.now()
        wanted = Q(status=PaymeOrder.PROCESSING, processing_at__lt=now - timedelta(seconds=60))
        # A payment can still land on a receipt after we gave the attempt up as unanswered
        wanted |= Q(status=PaymeOrder.PENDING, receipt_id__isnull=False, processing_at__gte=now - timedelta(hours=1))
        if refunds:
            wanted |= Q(status=PaymeOrder.PAID, paid_at__gte=now - timedelta(days=30))
        for order in PaymeOrder.objects.filter(wanted, is_test=payme.is_sandbox()).order_by('pk'):
            try:
                new = payme.sync(order).status
            except payme.PaymeUnavailable as exc:
                self.stderr.write(f'{now:%F %T} order {order.pk}: {exc}')
                continue
            if new != order.status:
                self.stdout.write(f'{now:%F %T} order {order.pk}: {order.status} -> {new}')
