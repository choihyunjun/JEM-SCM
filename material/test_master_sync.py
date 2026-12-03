"""ERP 마스터 동기화의 실행 기록과 자동 실행 (2026-12-03).

거래처·품목·BOM은 화면 단추로만 돌았고 실행 시각이 남지 않았다. 실행 기록을 남겨 화면에 보여 주고,
cron용 명령(sync_erp_master)을 추가했다. ERP 호출은 모두 가짜로 바꿔 검증한다.
"""
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from . import master_sync
from .models import BOMItem, MasterSyncRun, Product

COUNTS = {'total': 50, 'created': 3, 'updated': 12, 'unchanged': 35, 'skipped': 0, 'errors': [],
          'created_list': [], 'updated_list': []}
LINKED = {'total_headers': 30, 'matched': 12, 'updated': 2, 'skipped_no_vendor': 0, 'errors': []}
ERP_DOWN = {'total': 0, 'created': 0, 'updated': 0, 'unchanged': 0, 'skipped': 0, 'errors': ['ERP 거래처 조회 실패: timeout'],
            'created_list': [], 'updated_list': []}


class RecordedTests(TestCase):
    def test_success_keeps_the_counts_and_returns_the_result_untouched(self):
        result = master_sync.recorded(master_sync.VENDORS, lambda: COUNTS, master_sync.count_summary)
        run = MasterSyncRun.objects.get()
        self.assertIs(result, COUNTS)
        self.assertEqual((run.kind, run.trigger, run.status), ('vendors', 'manual', 'done'))
        self.assertEqual(run.summary, {'total': 50, 'created': 3, 'updated': 12, 'skipped': 0})
        self.assertIsNotNone(run.finished_at)

    def test_erp_failure_is_recorded_as_failed(self):
        master_sync.recorded(master_sync.ITEMS, lambda: ERP_DOWN, master_sync.count_summary)
        run = MasterSyncRun.objects.get()
        self.assertEqual((run.status, run.error), ('failed', 'ERP 거래처 조회 실패: timeout'))

    def test_exception_is_recorded_and_raised_again(self):
        def boom():
            raise RuntimeError('연결 끊김')
        with self.assertRaises(RuntimeError):
            master_sync.recorded(master_sync.VENDORS, boom, master_sync.count_summary)
        run = MasterSyncRun.objects.get()
        self.assertEqual((run.status, run.error), ('failed', '연결 끊김'))

    def test_partial_errors_with_rows_still_count_as_done(self):
        partial = dict(COUNTS, errors=['품번 X: 형식 오류'])
        master_sync.recorded(master_sync.ITEMS, lambda: partial, master_sync.count_summary)
        self.assertEqual(MasterSyncRun.objects.get().status, 'done')


class ScreenTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='syncer', first_name='길동', last_name='홍', is_superuser=True)
        self.client.force_login(self.user)
        self.url = reverse('material:erp_master_sync')

    def test_cards_say_no_record_before_the_first_run(self):
        html = self.client.get(self.url).content.decode()
        self.assertEqual(html.count('최근 동기화 기록 없음'), 3)

    def test_pressing_the_button_records_who_and_how_many(self):
        with patch('material.erp_api.sync_erp_vendors', return_value=COUNTS):
            html = self.client.post(self.url, {'action': 'sync_vendors'}).content.decode()
        run = MasterSyncRun.objects.get()
        self.assertEqual((run.kind, run.trigger, run.user, run.status), ('vendors', 'manual', self.user, 'done'))
        self.assertIn('신규 3 · 갱신 12', html)
        self.assertIn(self.user.get_full_name(), html)
        self.assertEqual(html.count('최근 동기화 기록 없음'), 2)         # 품목·업체 연결은 아직 없다

    def test_latest_run_wins_and_failure_is_shown(self):
        master_sync.recorded(master_sync.ITEMS, lambda: COUNTS, master_sync.count_summary, trigger=master_sync.AUTO)
        master_sync.recorded(master_sync.ITEMS, lambda: ERP_DOWN, master_sync.count_summary, trigger=master_sync.AUTO)
        runs = master_sync.last_runs()
        self.assertTrue(runs['items']['failed'])
        self.assertIn('자동 · 실패', runs['items']['text'])
        self.assertIn('sync-last failed', self.client.get(self.url).content.decode())

    def test_time_is_shown_in_korean_time(self):
        from datetime import datetime, timezone as utc
        master_sync.recorded(master_sync.VENDORS, lambda: COUNTS, master_sync.count_summary, trigger=master_sync.AUTO)
        MasterSyncRun.objects.update(finished_at=datetime(2026, 12, 2, 18, 23, tzinfo=utc.utc))    # 한국 12/3 03:23
        self.assertIn('최근 동기화 2026-12-03 03:23 · 자동 · 신규 3 · 갱신 12', master_sync.last_runs()['vendors']['text'])


class AutoCommandTests(TestCase):
    @override_settings(ERP_ENABLED=True)
    def test_vendors_run_before_items_and_both_are_recorded_as_auto(self):
        order = []
        with patch('material.erp_api.sync_erp_vendors', side_effect=lambda: order.append('vendors') or COUNTS), \
             patch('material.erp_api.sync_erp_items', side_effect=lambda: order.append('items') or COUNTS), \
             patch('material.erp_api.link_vendor_by_incoming', return_value=LINKED):
            call_command('sync_erp_master', stdout=StringIO())
        self.assertEqual(order, ['vendors', 'items'])
        self.assertEqual(sorted(MasterSyncRun.objects.values_list('kind', 'trigger', 'status')),
                         [('items', 'auto', 'done'), ('link_vendors', 'auto', 'done'), ('vendors', 'auto', 'done')])

    @override_settings(ERP_ENABLED=True)
    def test_items_still_run_when_vendors_blow_up(self):
        with patch('material.erp_api.sync_erp_vendors', side_effect=RuntimeError('ERP 끊김')), \
             patch('material.erp_api.sync_erp_items', return_value=COUNTS), \
             patch('material.erp_api.link_vendor_by_incoming', return_value=LINKED):
            call_command('sync_erp_master', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(dict(MasterSyncRun.objects.values_list('kind', 'status')),
                         {'vendors': 'failed', 'items': 'done', 'link_vendors': 'done'})

    @override_settings(ERP_ENABLED=False)
    def test_nothing_happens_when_erp_is_off(self):
        with patch('material.erp_api.sync_erp_vendors') as vendors:
            call_command('sync_erp_master', stdout=StringIO())
        vendors.assert_not_called()
        self.assertFalse(MasterSyncRun.objects.exists())

    @override_settings(ERP_ENABLED=True)
    def test_bom_option_refreshes_bom_only(self):
        with patch('material.master_sync.refresh_all_bom', return_value=(5, 1, 0, [])) as refresh, \
             patch('material.master_sync.discover_new_bom', return_value=(2, 7, 0, [])) as discover, \
             patch('material.erp_api.sync_erp_vendors') as vendors:
            call_command('sync_erp_master', '--bom', stdout=StringIO())
        refresh.assert_called_once()
        discover.assert_called_once()
        vendors.assert_not_called()
        run = MasterSyncRun.objects.get()
        self.assertEqual((run.kind, run.trigger, run.status), ('bom', 'auto', 'done'))
        self.assertEqual(run.summary, {'synced': 5, 'new': 2, 'skipped': 1, 'errors': 0})
        self.assertIn('자동 · 갱신 5 · 신규 BOM 2', master_sync.last_runs()['bom']['text'])

    @override_settings(ERP_ENABLED=True)
    def test_new_bom_search_is_skipped_when_the_erp_does_not_answer_at_all(self):
        with patch('material.master_sync.refresh_all_bom', return_value=(0, 0, 20, ['A-1: timeout'])), \
             patch('material.master_sync.discover_new_bom') as discover:
            call_command('sync_erp_master', '--bom', stdout=StringIO())
        discover.assert_not_called()
        run = MasterSyncRun.objects.get()
        self.assertEqual((run.status, run.error), ('failed', 'A-1: timeout'))


def bom_rows(parent, *children):
    return [{'itemparentCd': parent, 'itemparentNm': parent, 'itemchildCd': child, 'itemchildNm': child,
             'bomSq': i + 1, 'justQt': 1, 'lossRt': 0, 'realQt': qty, 'useYn': '1'}
            for i, (child, qty) in enumerate(children)]


class SafeBomRefreshTests(TestCase):
    """자동 BOM 갱신은 지우고 시작하지 않는다. ERP가 답하지 않으면 있던 BOM이 남아야 한다."""

    def setUp(self):
        for no in ('A-1', 'A-2', 'A-3'):
            product = Product.objects.create(part_no=no, part_name=no)
            BOMItem.objects.create(product=product, seq=1, child_part_no='OLD', child_part_name='OLD',
                                   net_qty=1, loss_rate=0, required_qty=1)

    def children(self, part_no):
        return list(BOMItem.objects.filter(product__part_no=part_no).values_list('child_part_no', flat=True))

    def test_erp_down_leaves_every_bom_as_it_was(self):
        with patch('material.erp_api.fetch_erp_bom', return_value=(False, None, 'timeout')):
            result = master_sync.refresh_all_bom()
        self.assertEqual(result[:3], (0, 0, 3))
        self.assertEqual([self.children(no) for no in ('A-1', 'A-2', 'A-3')], [['OLD']] * 3)
        self.assertEqual(Product.objects.count(), 3)

    def test_only_products_the_erp_answered_for_are_replaced(self):
        def erp(part_no):
            if part_no == 'A-1':
                return True, bom_rows('A-1', ('NEW-1', 2), ('NEW-2', 3)), None
            if part_no == 'A-2':
                return True, [], None                     # ERP에 BOM 없음 → 그대로 둔다
            if part_no == 'A-3':
                return False, None, 'timeout'             # 조회 실패 → 그대로 둔다
            return True, [], None                         # 자품(원재료)은 ERP에 BOM이 없다
        with patch('material.erp_api.fetch_erp_bom', side_effect=erp):
            synced, skipped, errors, error_list = master_sync.refresh_all_bom()
        self.assertEqual((synced, skipped, errors), (1, 1, 1))
        self.assertEqual(self.children('A-1'), ['NEW-1', 'NEW-2'])
        self.assertEqual((self.children('A-2'), self.children('A-3')), (['OLD'], ['OLD']))
        self.assertIn('A-3', error_list[0])

    def test_stops_after_a_run_of_failures(self):
        for i in range(40):
            Product.objects.create(part_no=f'B-{i:02d}', part_name='b')
        with patch('material.erp_api.fetch_erp_bom', return_value=(False, None, 'timeout')) as erp:
            synced, _skipped, errors, error_list = master_sync.refresh_all_bom()
        self.assertEqual((synced, errors, erp.call_count), (0, master_sync.STOP_AFTER_FAILURES, master_sync.STOP_AFTER_FAILURES))
        self.assertIn('중단', error_list[-1])

    def test_bom_screen_shows_the_last_run_in_korean_time(self):
        from datetime import datetime, timezone as utc
        master_sync.recorded(master_sync.BOM, lambda: (3, 0, 0, []), master_sync.bom_summary, trigger=master_sync.AUTO)
        MasterSyncRun.objects.update(finished_at=datetime(2026, 12, 2, 18, 45, tzinfo=utc.utc))
        self.assertEqual(master_sync.last_bom_sync_text(), '2026-12-03 03:45 (자동)')


class DiscoverNewBomTests(TestCase):
    """새 제품의 BOM: ERP는 모품을 지정해야만 BOM을 주므로, BOM이 없는 제품 품목을 하나씩 물어본다."""

    def setUp(self):
        from orders.models import Part
        Part.objects.create(part_no='F-NEW', part_name='새 제품', account_type='FINISHED')
        Part.objects.create(part_no='F-NOBOM', part_name='ERP에도 BOM 없음', account_type='FINISHED')
        Part.objects.create(part_no='F-HAVE', part_name='이미 등록', account_type='FINISHED')
        Part.objects.create(part_no='R-1', part_name='원재료', account_type='RAW')
        Product.objects.create(part_no='F-HAVE', part_name='이미 등록')
        for no in ('F-NEW', 'F-NOBOM', 'F-HAVE'):
            self.move(no)

    def move(self, part_no, days_ago=10):
        """수불 기록 1건: 요즘 쓰는 제품으로 만든다."""
        from datetime import timedelta
        from django.utils import timezone
        from orders.models import Part
        from .models import MaterialTransaction
        MaterialTransaction.objects.create(
            transaction_no=f'MV-{MaterialTransaction.objects.count()}', transaction_type='IN_MANUAL',
            part=Part.objects.get(part_no=part_no), quantity=1, date=timezone.now() - timedelta(days=days_ago))

    def erp(self, asked):
        def answer(part_no):
            asked.append(part_no)
            if part_no == 'F-NEW':
                return True, bom_rows('F-NEW', ('S-1', 1), ('R-1', 2)), None
            if part_no == 'S-1':                               # 반제품: ERP에 하위 BOM이 있다
                return True, bom_rows('S-1', ('R-1', 5)), None
            return True, [], None
        return answer

    def test_registers_products_the_erp_has_a_bom_for_with_their_sub_assemblies(self):
        asked = []
        with patch('material.erp_api.fetch_erp_bom', side_effect=self.erp(asked)):
            found, none, errors, _ = master_sync.discover_new_bom()
        self.assertEqual((found, none, errors), (1, 1, 0))
        self.assertEqual(sorted(Product.objects.values_list('part_no', flat=True)), ['F-HAVE', 'F-NEW', 'S-1'])
        self.assertEqual(list(BOMItem.objects.filter(product__part_no='F-NEW').values_list('child_part_no', flat=True)),
                         ['S-1', 'R-1'])
        self.assertNotIn('F-HAVE', asked)                      # 이미 등록된 제품은 다시 묻지 않는다 (갱신 단계의 일)

    def test_second_run_finds_nothing_new(self):
        with patch('material.erp_api.fetch_erp_bom', side_effect=self.erp([])):
            master_sync.discover_new_bom()
            found, none, _errors, _ = master_sync.discover_new_bom()
        self.assertEqual((found, none), (0, 1))

    def test_erp_failure_registers_nothing_and_stops_after_a_run_of_failures(self):
        from orders.models import Part
        for i in range(40):
            Part.objects.create(part_no=f'F-X{i:02d}', part_name='x', account_type='FINISHED')
            self.move(f'F-X{i:02d}')
        with patch('material.erp_api.fetch_erp_bom', return_value=(False, None, 'timeout')) as erp:
            found, _none, errors, error_list = master_sync.discover_new_bom()
        self.assertEqual((found, errors, erp.call_count), (0, master_sync.STOP_AFTER_FAILURES, master_sync.STOP_AFTER_FAILURES))
        self.assertEqual(Product.objects.count(), 1)
        self.assertIn('중단', error_list[-1])

    def test_products_not_used_for_a_year_are_not_asked_until_they_move_or_hold_stock(self):
        from orders.models import Part
        from .models import MaterialStock, Warehouse
        Part.objects.create(part_no='F-OLD', part_name='단종', account_type='FINISHED')
        Part.objects.create(part_no='F-STOCK', part_name='재고만 있음', account_type='FINISHED')
        self.move('F-OLD', days_ago=500)
        MaterialStock.objects.create(part=Part.objects.get(part_no='F-STOCK'),
                                     warehouse=Warehouse.objects.create(code='2000', name='w'), quantity=5)
        asked = []
        with patch('material.erp_api.fetch_erp_bom', side_effect=self.erp(asked)):
            master_sync.discover_new_bom()
        self.assertNotIn('F-OLD', asked)
        self.assertIn('F-STOCK', asked)
        self.move('F-OLD', days_ago=1)                         # 다시 쓰기 시작하면 다음 실행에서 묻는다
        with patch('material.erp_api.fetch_erp_bom', side_effect=self.erp(asked)):
            master_sync.discover_new_bom()
        self.assertIn('F-OLD', asked)


class BomErrorRecordTests(TestCase):
    """2026-12-03 첫 자동 실행: 43건이 실패했는데 건수만 남아 원인을 알 수 없었다."""

    def setUp(self):
        for no in ('A-1', 'A-2', 'A-3'):
            Product.objects.create(part_no=no, part_name=no)

    def test_a_failure_that_passes_on_the_second_try_is_not_an_error(self):
        calls = []

        def erp(part_no):
            calls.append(part_no)
            if part_no == 'A-2' and calls.count('A-2') == 1:
                raise RuntimeError('database is locked')
            return True, bom_rows(part_no, ('C-1', 1)), None

        with patch('material.erp_api.fetch_erp_bom', side_effect=erp):
            synced, skipped, errors, error_list = master_sync.refresh_all_bom()
        self.assertEqual((synced, skipped, errors, error_list), (3, 0, 0, []))
        self.assertEqual(calls.count('A-2'), 2)
        self.assertTrue(BOMItem.objects.filter(product__part_no='A-2', child_part_no='C-1').exists())

    @override_settings(ERP_ENABLED=True)
    def test_part_numbers_and_reasons_are_kept_in_the_run_record_and_the_log(self):
        def erp(part_no):
            if part_no == 'A-2':
                raise RuntimeError('database is locked')
            return True, bom_rows(part_no, ('C-1', 1)), None

        out = StringIO()
        with patch('material.erp_api.fetch_erp_bom', side_effect=erp):
            call_command('sync_erp_master', '--bom', stdout=out)
        run = MasterSyncRun.objects.get()
        self.assertEqual((run.status, run.summary['synced'], run.summary['errors']), ('done', 2, 1))
        self.assertEqual(run.summary['error_list'], ['A-2: RuntimeError: database is locked'])
        self.assertIn('오류 A-2: RuntimeError: database is locked', out.getvalue())
        self.assertIn('갱신 2 · 신규 BOM 0 · 오류 1', master_sync.last_runs()['bom']['text'])
