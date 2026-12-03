"""ERP 마스터를 변경분만 받기 (2026-12-03).

ERP 조회의 확인일시(confirmDt) 조건으로 지난 성공 실행 이후 추가·변경된 것만 받는다.
거래처·품목은 낮에 1시간마다, BOM은 평일에 바뀐 모품만(일요일은 전체). ERP 호출은 모두 가짜로 바꿔 검증한다.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from . import erp_api, master_sync
from .models import BOMItem, MasterSyncRun, Product

COUNTS = {'total': 2, 'created': 1, 'updated': 1, 'unchanged': 0, 'skipped': 0, 'errors': []}
NOT_SUNDAY = (timezone.localtime().weekday() + 1) % 7          # 오늘이 '전체 받는 요일'이 아니게


def done_run(kind, started, summary=None):
    run = MasterSyncRun.objects.create(kind=kind, trigger='auto', status='done', summary=summary or {})
    MasterSyncRun.objects.filter(pk=run.pk).update(started_at=started)
    return run


def bom_rows(parent, *children):
    return [{'itemparentCd': parent, 'itemparentNm': parent, 'itemchildCd': code, 'itemchildNm': code,
             'bomSq': i, 'justQt': qty, 'realQt': qty, 'lossRt': 0, 'useYn': '1'} for i, (code, qty) in enumerate(children, 1)]


@override_settings(ERP_ENABLED=True)
class HourlyChangesTests(TestCase):
    def test_asks_only_for_changes_since_the_last_successful_run_with_a_margin(self):
        started = datetime(2026, 12, 3, 1, 0, tzinfo=dt_timezone.utc)            # 한국 시각 10:00
        done_run('vendors', started)
        done_run('items', started)
        with patch('material.erp_api.sync_erp_vendors', return_value=COUNTS) as vendors, \
             patch('material.erp_api.sync_erp_items', return_value=COUNTS) as items, \
             patch('material.erp_api.link_vendor_by_incoming') as link:
            call_command('sync_erp_master', '--changes', stdout=StringIO())
        vendors.assert_called_once_with(confirm_dt='20261203093000')
        items.assert_called_once_with(confirm_dt='20261203093000')
        link.assert_not_called()                                                  # 입고 이력 연결은 새벽에만

    def test_without_a_successful_run_everything_is_fetched(self):
        MasterSyncRun.objects.create(kind='items', trigger='auto', status='failed')
        with patch('material.erp_api.sync_erp_vendors', return_value=COUNTS), \
             patch('material.erp_api.sync_erp_items', return_value=COUNTS) as items:
            call_command('sync_erp_master', '--changes', stdout=StringIO())
        items.assert_called_once_with()

    def test_the_condition_reaches_the_erp_request(self):
        with patch('material.erp_api.call_erp_api', return_value=(True, {'resultData': []}, None)) as call:
            erp_api.fetch_erp_items(confirm_dt='20261203093000')
            erp_api.fetch_erp_vendors(confirm_dt='20261203093000')
            erp_api.fetch_erp_bom('A-1', confirm_dt='20261203093000')
            erp_api.fetch_erp_items()
        bodies = [c.args[1] for c in call.call_args_list]
        self.assertEqual([b.get('confirmDt') for b in bodies], ['20261203093000'] * 3 + [None])


class BomChangesTests(TestCase):
    def setUp(self):
        for no in ('A-1', 'A-2', 'A-3'):
            product = Product.objects.create(part_no=no, part_name=no)
            BOMItem.objects.create(product=product, seq=1, child_part_no='OLD', child_part_name='OLD',
                                   net_qty=1, loss_rate=0, required_qty=1)
        self.asked = []

    def erp(self, changed):
        def answer(part_no, confirm_dt=None):
            self.asked.append((part_no, confirm_dt))
            if part_no in ('A-1', 'A-2', 'A-3') and (confirm_dt is None or part_no in changed):
                return True, bom_rows(part_no, ('NEW', 2)), None
            return True, [], None
        return answer

    def children(self, part_no):
        return list(BOMItem.objects.filter(product__part_no=part_no).values_list('child_part_no', flat=True))

    def test_only_products_changed_in_the_erp_are_fetched_again(self):
        done_run('bom', timezone.now() - timedelta(hours=20))
        with patch('material.master_sync.FULL_BOM_WEEKDAY', NOT_SUNDAY), \
             patch('material.erp_api.fetch_erp_bom', side_effect=self.erp(changed={'A-2'})):
            result = master_sync.auto_bom()
        self.assertEqual((result['synced'], result['skipped'], result['errors']), (1, 2, 0))
        self.assertEqual((self.children('A-1'), self.children('A-2'), self.children('A-3')), (['OLD'], ['NEW'], ['OLD']))
        self.assertTrue(all(since for part_no, since in self.asked if part_no in ('A-1', 'A-3')))

    def test_products_that_failed_last_time_are_fetched_even_if_unchanged(self):
        done_run('bom', timezone.now() - timedelta(hours=20), {'synced': 2, 'errors': 1, 'error_list': ['A-3: database is locked']})
        with patch('material.master_sync.FULL_BOM_WEEKDAY', NOT_SUNDAY), \
             patch('material.erp_api.fetch_erp_bom', side_effect=self.erp(changed=set())):
            result = master_sync.auto_bom()
        self.assertEqual((result['synced'], self.children('A-3'), self.children('A-1')), (1, ['NEW'], ['OLD']))

    def test_everything_is_fetched_on_the_full_day_or_when_asked_or_without_a_record(self):
        for case in ('sunday', 'full', 'no record'):
            with self.subTest(case):
                MasterSyncRun.objects.all().delete()
                BOMItem.objects.update(child_part_no='OLD')
                if case != 'no record':
                    done_run('bom', timezone.now() - timedelta(hours=20))
                weekday = timezone.localtime().weekday() if case == 'sunday' else NOT_SUNDAY
                with patch('material.master_sync.FULL_BOM_WEEKDAY', weekday), \
                     patch('material.erp_api.fetch_erp_bom', side_effect=self.erp(changed=set())):
                    result = master_sync.auto_bom(full=(case == 'full'))
                self.assertEqual(result['synced'], 3)

    def test_erp_failure_while_asking_for_changes_is_an_error_and_keeps_the_bom(self):
        done_run('bom', timezone.now() - timedelta(hours=20))
        with patch('material.master_sync.FULL_BOM_WEEKDAY', NOT_SUNDAY), \
             patch('material.erp_api.fetch_erp_bom', return_value=(False, None, 'timeout')):
            result = master_sync.auto_bom()
        self.assertEqual((result['synced'], result['errors'], self.children('A-1')), (0, 3, ['OLD']))
        self.assertIn('A-1: timeout', result['error_list'])
