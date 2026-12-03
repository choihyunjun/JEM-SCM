"""ERP 마스터 자동 동기화 (cron 호출용).

- 기본: 거래처 → 품목 → 입고 이력으로 업체 연결 (품목의 주거래처 연결에 거래처가 먼저 있어야 한다)
  연결 업체는 최근 입고 업체를 우선한다. 업체가 이관돼도 ERP 주거래처는 옛 업체로 남기 때문이다.
- --changes: 거래처 → 품목을 지난 성공 실행 이후 ERP에서 추가·변경된 것만 (낮에 1시간마다)
- --bom: 등록된 모품의 BOM을 지우지 않고 하나씩 갱신한 뒤, BOM이 없는 제품을 ERP에서 찾아 등록 (master_sync.auto_bom)
  평소에는 ERP에서 바뀐 모품만 다시 받고, 일요일이나 --full을 주면 전체를 다시 받는다

실행 기록은 MasterSyncRun에 '자동'으로 남고, ERP 마스터 동기화 화면에 최근 시각으로 보인다.
"""
from django.conf import settings
from django.core.management.base import BaseCommand

from material import master_sync


class Command(BaseCommand):
    help = 'ERP 거래처·품목(기본) 또는 BOM(--bom)을 받아 온다'

    def add_arguments(self, parser):
        parser.add_argument('--bom', action='store_true', help='거래처·품목 대신 BOM을 갱신')
        parser.add_argument('--changes', action='store_true', help='거래처·품목을 ERP에서 바뀐 것만 받는다')
        parser.add_argument('--full', action='store_true', help='--bom과 함께: 바뀐 것만이 아니라 전체를 다시 받는다')

    def handle(self, *args, **options):
        if not getattr(settings, 'ERP_ENABLED', False):
            self.stdout.write('ERP 비활성화 상태, 건너뜀')
            return
        from material import erp_api
        if options['bom']:
            jobs = [(master_sync.BOM, lambda: master_sync.auto_bom(full=options['full']), master_sync.auto_bom_summary)]
        elif options['changes']:
            jobs = [(master_sync.VENDORS, self.changes(master_sync.VENDORS, erp_api.sync_erp_vendors), master_sync.count_summary),
                    (master_sync.ITEMS, self.changes(master_sync.ITEMS, erp_api.sync_erp_items), master_sync.count_summary)]
        else:
            jobs = [(master_sync.VENDORS, erp_api.sync_erp_vendors, master_sync.count_summary),
                    (master_sync.ITEMS, erp_api.sync_erp_items, master_sync.count_summary),
                    (master_sync.LINK_VENDORS,
                     lambda: erp_api.link_vendor_by_incoming(months=master_sync.AUTO_LINK_MONTHS), master_sync.link_summary)]
        for kind, func, summarize in jobs:
            try:
                result = master_sync.recorded(kind, func, summarize, trigger=master_sync.AUTO)
            except Exception as exc:      # 하나가 실패해도 다음 것은 돌린다. 실패는 실행 기록에 남는다
                self.stderr.write(f'{kind} 실패: {exc}')
                continue
            summary, error = summarize(result)
            error_list = summary.pop('error_list', [])
            self.stdout.write(f'{kind}: {summary}' + (f' / 오류: {error}' if error else ''))
            for line in error_list:                    # 오류 품번·사유를 cron 로그에도 남긴다
                self.stdout.write(f'  오류 {line}')

    @staticmethod
    def changes(kind, sync):
        """지난 성공 실행 이후 바뀐 것만 받는 실행. 성공 기록이 없으면 전체를 받는다. 기준 시각은 실행 직전에 정한다."""
        def run():
            since = master_sync.changed_since(kind)
            return sync(confirm_dt=since) if since else sync()
        return run
