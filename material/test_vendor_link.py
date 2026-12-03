"""품목의 연결 업체는 최근 입고 업체를 우선한다 (2026-12-03).

송현테크 → 세영산업으로 이관된 품목 15개가 ERP 품목등록의 주거래처(송현테크) 때문에 SCM에서도 송현테크로
남아 있었다. 입고 이력으로 고쳐도 품목 동기화가 ERP 주거래처로 되돌렸다. ERP 호출은 모두 가짜로 바꿔 검증한다.
"""
from io import BytesIO, StringIO
from unittest.mock import patch

import openpyxl
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from orders import vendor_mismatch
from orders.models import Part, Vendor

from . import erp_api
from .models import MasterSyncRun


def erp_item(code, main_vendor=''):
    return {'itemCd': code, 'itemNm': code + ' 품명', 'acctFg': '0', 'itemgrpNm': '일반', 'trmainCd': main_vendor}


class Base(TestCase):
    def setUp(self):
        self.old = Vendor.objects.create(name='송현테크', code='V1', erp_code='01580')
        self.new = Vendor.objects.create(name='세영산업', code='V2', erp_code='02768')
        self.part = Part.objects.create(part_no='P5G-14100', part_name='KNOB', vendor=self.old)

    def sync_items(self, *items):
        with patch('material.erp_api.fetch_erp_items', return_value=(True, list(items), None)):
            return erp_api.sync_erp_items()

    def link(self, *receipts):
        """receipts: (입고번호, 입고일, 거래처코드, [품번...])"""
        headers = [{'rcvNb': nb, 'rcvDt': dt, 'trCd': tr, 'attrNm': tr} for nb, dt, tr, _ in receipts]
        details = {nb: [{'itemCd': code} for code in codes] for nb, _dt, _tr, codes in receipts}
        with patch('material.erp_api.fetch_erp_incoming_headers', return_value=(True, headers, None)), \
             patch('material.erp_api.fetch_erp_incoming_detail', side_effect=lambda nb: (True, details[nb], None)):
            return erp_api.link_vendor_by_incoming(months=1)


class RuleTests(Base):
    def test_item_sync_does_not_put_back_the_erp_main_vendor_after_an_incoming_link(self):
        result = self.link(('RV1', '20261117', '02768', ['P5G-14100']))
        self.assertEqual(result['updated'], 1)
        self.sync_items(erp_item('P5G-14100', '01580'))
        self.part.refresh_from_db()
        self.assertEqual((self.part.vendor, self.part.erp_main_vendor, self.part.incoming_vendor_date),
                         (self.new, self.old, '20261117'))

    def test_part_without_incoming_history_still_follows_the_erp_main_vendor(self):
        self.sync_items(erp_item('P5G-14100', '02768'))
        self.part.refresh_from_db()
        self.assertEqual((self.part.vendor, self.part.erp_main_vendor, self.part.incoming_vendor_date), (self.new, self.new, ''))

    def test_recording_the_erp_main_vendor_alone_is_not_counted_as_an_update(self):
        self.sync_items(erp_item('P5G-14100', '01580'))                 # 품명 등을 ERP 값으로 맞춘 뒤
        Part.objects.update(erp_main_vendor=None)
        result = self.sync_items(erp_item('P5G-14100', '01580'))
        self.part.refresh_from_db()
        self.assertEqual((result['updated'], result['unchanged'], self.part.erp_main_vendor), (0, 1, self.old))

    def test_new_part_gets_the_erp_main_vendor(self):
        self.sync_items(erp_item('NEW-1', '02768'))
        part = Part.objects.get(part_no='NEW-1')
        self.assertEqual((part.vendor, part.erp_main_vendor), (self.new, self.new))

    def test_latest_incoming_wins_and_an_older_window_does_not_undo_it(self):
        self.link(('RV1', '20261101', '01580', ['P5G-14100']), ('RV2', '20261117', '02768', ['P5G-14100']))
        self.part.refresh_from_db()
        self.assertEqual((self.part.vendor, self.part.incoming_vendor_date), (self.new, '20261117'))
        result = self.link(('RV1', '20261101', '01580', ['P5G-14100']))       # 옛 입고만 다시 훑어도
        self.part.refresh_from_db()
        self.assertEqual((result['updated'], self.part.vendor, self.part.incoming_vendor_date), (0, self.new, '20261117'))

    def test_incoming_from_the_same_vendor_records_the_date_without_counting_an_update(self):
        result = self.link(('RV1', '20261120', '01580', ['P5G-14100']))
        self.part.refresh_from_db()
        self.assertEqual((result['updated'], self.part.vendor, self.part.incoming_vendor_date), (0, self.old, '20261120'))


class MismatchTests(Base):
    def setUp(self):
        super().setUp()
        Part.objects.create(part_no='SAME-1', part_name='같음', vendor=self.old)
        Part.objects.create(part_no='NOERP-1', part_name='ERP 주거래처 없음')
        self.link(('RV1', '20261117', '02768', ['P5G-14100', 'NOERP-1']), ('RV2', '20261118', '01580', ['SAME-1']))
        self.sync_items(erp_item('P5G-14100', '01580'), erp_item('SAME-1', '01580'), erp_item('NOERP-1', ''))
        self.client.force_login(User.objects.create_superuser('admin', password='x'))

    def test_only_parts_whose_erp_main_vendor_differs_are_listed(self):
        self.assertEqual(sorted(vendor_mismatch.mismatched_parts().values_list('part_no', flat=True)), ['NOERP-1', 'P5G-14100'])

    def test_screen_says_so_and_shows_the_erp_vendor_under_the_linked_one(self):
        html = self.client.get(reverse('part_list')).content.decode()
        self.assertIn('ERP와 주거래처가 다릅니다 · 2건', html)
        self.assertIn(reverse('part_vendor_mismatch_export'), html)
        self.assertIn('ERP 주거래처: 송현테크', html)
        self.assertIn('ERP 주거래처: 없음', html)

    def test_no_notice_when_everything_matches(self):
        Part.objects.update(erp_main_vendor=None, incoming_vendor_date='')
        self.assertNotIn('ERP와 주거래처가 다릅니다', self.client.get(reverse('part_list')).content.decode())

    def test_excel_lists_what_to_fix_in_the_erp(self):
        response = self.client.get(reverse('part_vendor_mismatch_export'))
        self.assertEqual(response.status_code, 200)
        rows = list(openpyxl.load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[1:], [
            ('NOERP-1', 'NOERP-1 품명', '일반', '세영산업', '02768', '없음', None, '2026-11-17'),
            ('P5G-14100', 'P5G-14100 품명', '일반', '세영산업', '02768', '송현테크', '01580', '2026-11-17'),
        ])

    def test_vendor_account_cannot_download(self):
        self.client.logout()
        self.assertNotEqual(self.client.get(reverse('part_vendor_mismatch_export')).status_code, 200)


class NightlyTests(TestCase):
    @override_settings(ERP_ENABLED=True)
    def test_incoming_link_runs_every_night_after_items(self):
        order = []
        counts = {'total': 1, 'created': 0, 'updated': 0, 'unchanged': 1, 'skipped': 0, 'errors': []}
        linked = {'total_headers': 30, 'matched': 12, 'updated': 2, 'skipped_no_vendor': 0, 'errors': []}
        with patch('material.erp_api.sync_erp_vendors', side_effect=lambda: order.append('vendors') or counts), \
             patch('material.erp_api.sync_erp_items', side_effect=lambda: order.append('items') or counts), \
             patch('material.erp_api.link_vendor_by_incoming', side_effect=lambda months: order.append(f'link {months}') or linked):
            call_command('sync_erp_master', stdout=StringIO())
        self.assertEqual(order, ['vendors', 'items', 'link 1'])
        run = MasterSyncRun.objects.get(kind='link_vendors')
        self.assertEqual((run.trigger, run.status, run.summary['updated']), ('auto', 'done', 2))
