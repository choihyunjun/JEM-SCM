"""발주 잔량: 발주 미납 현황 올리기(파일·붙여넣기, 올릴 때마다 통째로 바꾸기), 품목별 잔량·박스 수·남은 수량 계산, 권한."""
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import CustomerBacklogRow, CustomerBacklogUpload, CustomerShipItem, CustomerShipListRow
from .order_backlog import backlog_status, left_by_part
from .test_overseas_orders import ORDER_HEAD, order_book


def open_order(order_no, order_line, part, open_qty, due, supplier_part=None, remark='12월_정규발주_상품', order_qty=None):
    return [order_no, order_line, part, f'품명 {part}', supplier_part or part, None, '무검사', 'EA',
            order_qty or open_qty, 0, 0, open_qty, due, remark, None, 36.1, 2000, 2000, 'N', False, '주식회사 경신']


ROWS = [
    open_order('4501325190', '00070', 'CKC14-30008', 1_600_000, '2026-12-31', supplier_part='5061-0239'),
    open_order('4501320201', '00030', 'CKC14-30008', 504_000, '2026-12-09', supplier_part='5061-0239',
               remark='KSNA 자재발주 대응(비고란 베트남 입력 필수)'),
    open_order('4501325190', '00010', 'CKC1C-00200', 83_700, '2026-12-31'),
    open_order('4501325190', '00020', 'RKC02-98451', 0, '2026-12-31', order_qty=40_800),
    open_order('4501325190', '00090', 'ZZ-NOT-LISTED', 1_000, '2026-12-20'),
]


def pasted(rows):
    return '\n'.join('\t'.join('' if value is None else str(value) for value in values) for values in [ORDER_HEAD] + rows)


class OrderBacklogTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='backlog-test', is_superuser=True)
        self.client.force_login(self.user)
        for part_no, customer_part_no, box in (('5061-0239', 'CKC14-30008', 8000), ('CKC1C-00200', 'CKC1C-00200', 900),
                                               ('RKC02-98451', 'RKC02-98451', 800)):
            CustomerShipItem.objects.create(customer='경신', part_no=part_no, customer_part_no=customer_part_no,
                                            part_name=f'품명 {part_no}', box_qty=box)
        self.items = list(CustomerShipItem.objects.all())
        self.url = reverse('material:customer_backlog_upload')

    def upload(self, rows, **extra):
        file = SimpleUploadedFile('발주미납.xlsx', order_book(rows, **extra).getvalue())
        return self.client.post(self.url, {'file': file}, follow=True)

    def lines(self, **options):
        return {line['part_no']: line for line in backlog_status(self.items, **options)['lines']}

    def test_backlog_adds_up_open_quantity_per_part_and_counts_boxes(self):
        self.upload(ROWS)
        lines = self.lines()
        joint = lines['5061-0239']                         # 포털의 업체품번(진영 품번)으로 묶는다
        self.assertEqual(joint['open_qty'], 2_104_000)
        self.assertEqual(joint['open_boxes'], 263)
        self.assertEqual([(due['date'], due['quantity'], due['overseas']) for due in joint['dues']],
                         [(date(2026, 12, 9), 504_000, True), (date(2026, 12, 31), 1_600_000, False)])
        self.assertEqual(lines['CKC1C-00200']['left_boxes'], 93)            # 83,700 ÷ 900
        self.assertNotIn('RKC02-98451', lines)             # 남은 수량이 없으면 숨긴다
        self.assertIn('RKC02-98451', self.lines(show_all=True))
        self.assertEqual(list(lines)[0], '5061-0239')      # 납기가 빠른 품목부터

    def test_part_missing_from_master_is_listed_without_boxes(self):
        self.upload(ROWS)
        status = backlog_status(self.items)
        self.assertEqual(status['unknown'], ['ZZ-NOT-LISTED'])
        line = self.lines()['ZZ-NOT-LISTED']
        self.assertEqual((line['open_qty'], line['open_boxes'], line['left_boxes']), (1_000, None, None))

    def test_shipping_list_rows_from_the_upload_day_reduce_what_is_left(self):
        self.upload(ROWS)
        today = timezone.localdate()
        for ship_date, quantity in ((today - timedelta(days=1), 16_000), (today, 160_000), (today + timedelta(days=1), 8_000)):
            CustomerShipListRow.objects.create(customer='경신', ship_date=ship_date, part_no='5061-0239',
                                               lot_date=date(2026, 12, 1), quantity=quantity)
        joint = self.lines()['5061-0239']                  # 올리기 전날의 출하는 포털 미납량에 이미 반영돼 있다고 본다
        self.assertEqual((joint['planned'], joint['left'], joint['left_boxes']), (168_000, 1_936_000, 242))
        self.assertEqual(left_by_part(self.items)['5061-0239'], (1_936_000, 242))

    def test_uploading_again_replaces_the_whole_backlog(self):
        self.upload(ROWS)
        self.upload([open_order('4501330000', '00010', 'CKC1C-00200', 9_000, '2027-01-15')])
        self.assertEqual(CustomerBacklogUpload.objects.count(), 1)
        self.assertEqual(CustomerBacklogRow.objects.count(), 1)
        self.assertEqual(list(self.lines()), ['CKC1C-00200'])

    def test_pasted_table_and_daily_workbook_sheet_are_read(self):
        response = self.client.post(self.url, {'pasted': pasted(ROWS)}, follow=True)
        self.assertContains(response, '발주 잔량을 바꿨습니다')
        self.assertEqual(self.lines()['5061-0239']['open_qty'], 2_104_000)
        # 데일리 엑셀 파일: 다른 시트가 앞에 있어도 '발주미납현황2' 시트를 읽는다
        self.upload([open_order('1', '1', 'CKC1C-00200', 5, '2027-01-01')], sheet_name='출하리스트',
                    extra_sheets={'발주미납현황2': [ORDER_HEAD, ROWS[2]]})
        self.assertEqual(self.lines()['CKC1C-00200']['open_qty'], 83_700)

    def test_bad_file_keeps_the_previous_backlog(self):
        self.upload(ROWS)
        response = self.client.post(self.url, {'pasted': '아무 글자\t표가 아님'}, follow=True)
        self.assertContains(response, '발주 미납 표를 찾지 못했습니다')
        self.assertEqual(CustomerBacklogRow.objects.count(), len(ROWS))

    def test_tab_shows_backlog_and_list_tab_hint_carries_what_is_left(self):
        self.upload(ROWS)
        response = self.client.get(reverse('material:customer_shipping'), {'tab': 'backlog'})
        self.assertContains(response, '2,104,000')
        self.assertContains(response, 'name="boxes" form="csPlanForm"')
        response = self.client.get(reverse('material:customer_shipping'), {'tab': 'list'})
        hints = {hint['item'].part_no: hint for hint in response.context['ship']['hints']}
        self.assertEqual((hints['5061-0239']['left'], hints['5061-0239']['left_boxes']), (2_104_000, 263))

    def test_viewer_cannot_upload(self):
        viewer = User.objects.create(username='backlog-viewer')
        self.client.force_login(viewer)
        self.client.post(self.url, {'pasted': pasted(ROWS)})
        self.assertFalse(CustomerBacklogUpload.objects.exists())
