"""ERP 발주 받아 두기 (cron 호출용). 「원재료 발주」 화면의 발주 잔량·입고 예정일이 여기서 받은 것을 읽는다.

ERP를 조회만 한다. 받는 방식은 material/erp_purchase_orders.py 참고.
"""
from django.conf import settings
from django.core.management.base import BaseCommand

from material import erp_purchase_orders


class Command(BaseCommand):
    help = 'ERP 발주(원재료)를 받아 저장한다'

    def add_arguments(self, parser):
        parser.add_argument('--months', type=int, default=erp_purchase_orders.SYNC_MONTHS, help='최근 몇 달 치 발주서를 받을지')

    def handle(self, *args, **options):
        if not getattr(settings, 'ERP_ENABLED', False):
            self.stdout.write('ERP 비활성화 상태, 건너뜀')
            return
        result = erp_purchase_orders.sync(months=options['months'])
        if not result['ok']:
            self.stderr.write(f"ERP 발주 받기 실패: {result['error']}")
            return
        self.stdout.write('ERP 발주: 발주서 {headers}건 중 {asked}건 조회(실패 {failed}), 원재료 줄 {lines}건 저장, 삭제된 발주서 {removed}건'.format(**result))
