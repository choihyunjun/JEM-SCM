"""출하 이력 조회: 품번이나 날짜로 지난 출하를 찾고, 시리얼은 같은 품번·LOT으로 먼저 나간 수량에서 이어진다."""
from datetime import date
from io import BytesIO

import openpyxl
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .customer_shipping import shipping_list, shipping_summary
from .models import CustomerShipItem, CustomerShipListRow, CustomerShipRecord, CustomerShipUpload
from .shipping_history import shipping_history

PART, OTHER = '5161-0439', 'RKC08-12202'


class ShippingHistoryTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username='history-test', is_superuser=True))
        CustomerShipItem.objects.create(customer_part_no='RKC74-K0028', part_no=PART, part_name='LIF 74F TPA',
                                        box_qty=2000, sort_order=10)
        CustomerShipItem.objects.create(customer_part_no=OTHER, part_no=OTHER, part_name='TPA', box_qty=2500,
                                        sort_order=20)
        self.upload = CustomerShipUpload.objects.create(file_name='history.xlsx')
        self.count = 0
        # 같은 LOT(11/20)이 세 번에 나뉘어 나간다: 12/1에 두 줄(한 송장), 12/2에 한 줄
        self.record(PART, 4000, date(2026, 11, 20), 'AG1', date(2026, 12, 1))
        self.record(PART, 2000, date(2026, 11, 20), 'AG1', date(2026, 12, 1))
        self.record(PART, 6000, date(2026, 11, 20), 'AG2', date(2026, 12, 2))
        self.record(PART, 2000, date(2026, 11, 25), 'AG2', date(2026, 12, 2))
        self.record(OTHER, 5000, date(2026, 11, 28), 'AG3', date(2026, 12, 3))
        self.items = list(CustomerShipItem.objects.all())
        self.page_url = reverse('material:customer_shipping')

    def record(self, part_no, quantity, lot_date, invoice_no, invoice_date):
        self.count += 1
        CustomerShipRecord.objects.create(
            upload=self.upload, row_key=f'h{self.count}', part_no=part_no, quantity=quantity,
            lot_no=lot_date.strftime('%Y%m%d'), lot_date=lot_date, invoice_no=invoice_no,
            delivery_seq=f'{self.count:06d}', invoice_date=invoice_date, destination='사외창고')

    def find(self, part='', first=None, last=None):
        return shipping_history(self.items, {'part': part, 'first': first, 'last': last})

    def test_part_search_lists_every_shipment_with_serials(self):
        history = self.find(part='rkc74-k0028')                              # 고객 품번으로 쳐도 그 품목을 찾는다
        found = [(line['invoice_date'], line['lot_date'], line['quantity'], line['serial_start'], line['serial_end'])
                 for line in history['lines']]
        self.assertEqual(found, [                                            # 최근 것부터
            (date(2026, 12, 2), date(2026, 11, 25), 2000, 1, 1),             # 새 LOT은 1번부터
            (date(2026, 12, 2), date(2026, 11, 20), 6000, 4, 6),             # 앞서 3박스가 나갔으니 4번부터
            (date(2026, 12, 1), date(2026, 11, 20), 6000, 1, 3),             # 같은 송장의 두 줄은 한 건으로 묶인다
        ])
        self.assertEqual((history['count'], history['total_quantity'], history['lot_count'], history['part_count']),
                         (3, 14000, 2, 1))

    def test_date_search_keeps_serials_running_from_earlier_days(self):
        history = self.find(first=date(2026, 12, 2), last=date(2026, 12, 3))
        self.assertEqual([(line['part_no'], line['serial_start'], line['serial_end']) for line in history['lines']],
                         [(OTHER, 1, 2), (PART, 1, 1), (PART, 4, 6)])        # 기간 앞에 나간 3박스를 이어서 센다

    def test_two_part_filled_boxes_of_one_lot_do_not_share_a_serial(self):
        # 샘플처럼 덜 찬 박스(900개)가 같은 LOT에서 두 번 나가면 박스는 2개다. 누적 수량(1,800)으로 세면 1개로 잘못 센다.
        lot = date(2026, 12, 1)
        self.record(PART, 900, lot, 'AG4', date(2026, 12, 4))
        self.record(PART, 900, lot, 'AG5', date(2026, 12, 5))
        found = [(line['invoice_date'].day, line['serial_start'], line['serial_end'])
                 for line in self.find(part=PART)['lines'] if line['lot_date'] == lot]
        self.assertEqual(found, [(5, 2, 2), (4, 1, 1)])
        self.assertEqual(self.find(first=date(2026, 12, 5))['lines'][0]['serial_start'], 2)     # 기간 앞의 박스도 같게 센다
        summary = {row['item'].part_no: row for row in shipping_summary(self.items)[0]}
        self.assertEqual((summary[PART]['last_lot'], summary[PART]['last_serial']), (lot, 2))
        # 다음 출하리스트: 같은 LOT을 두 줄(도착처가 다름)로 넣으면 줄마다 박스를 센다 → 3번, 4번, 그다음은 5번부터
        day = date(2026, 12, 8)
        for quantity, place in ((1000, 'out'), (1000, 'songdo'), (4000, 'out')):
            CustomerShipListRow.objects.create(ship_date=day, part_no=PART, lot_date=lot, quantity=quantity,
                                               destination=place)
        listed = shipping_list(day, self.items)
        self.assertEqual([(line['serial_start'], line['serial_end']) for line in listed['lines']],
                         [(3, 3), (4, 4), (5, 6)])
        hint = next(hint for hint in listed['hints'] if hint['item'].part_no == PART)
        self.assertEqual(hint['last_serial'], 6)
        # 그 리스트의 송장이 아직 안 올라온 다음 날에도 번호가 이어진다
        CustomerShipListRow.objects.create(ship_date=date(2026, 12, 9), part_no=PART, lot_date=lot, quantity=2000,
                                           destination='out')
        self.assertEqual(shipping_list(date(2026, 12, 9), self.items)['lines'][0]['serial_start'], 7)

    def test_screen_shows_history_only_when_asked(self):
        page = self.client.get(self.page_url, {'tab': 'info'})
        self.assertContains(page, '출하 이력 조회')
        self.assertNotContains(page, 'csHistoryTable')                       # 평소에는 최종 기준 표만 보인다
        page = self.client.get(self.page_url, {'tab': 'info', 'hpart': PART})
        self.assertContains(page, 'csHistoryTable')
        self.assertContains(page, '3건 · 수량 합계 <strong>14,000</strong>', html=False)
        self.assertContains(page, '4 ~ 6')
        self.assertNotContains(page, '{#')
        # 날짜를 거꾸로 넣어도 바로잡아 찾는다
        page = self.client.get(self.page_url, {'tab': 'info', 'hfrom': '2026-12-03', 'hto': '2026-12-01'})
        self.assertContains(page, '4건 · 수량 합계 <strong>19,000</strong>', html=False)
        page = self.client.get(self.page_url, {'tab': 'info', 'hpart': 'NOPE'})
        self.assertContains(page, '조건에 맞는 출하 이력이 없습니다')

    def test_destination_comes_from_that_days_shipping_list(self):
        day, lot = date(2026, 12, 2), date(2026, 11, 20)
        CustomerShipListRow.objects.create(ship_date=day, part_no=PART, lot_date=lot, quantity=4000, destination='songdo')
        CustomerShipListRow.objects.create(ship_date=date(2026, 12, 3), part_no=OTHER, lot_date=date(2026, 11, 28),
                                           quantity=5000, destination='vietnam')
        places = lambda: {(line['invoice_date'], line['part_no'], line['lot_date']): line['ship_to']
                          for line in self.find()['lines']}
        found = places()
        self.assertEqual(found[(day, PART, lot)], '송도공장')
        self.assertEqual(found[(date(2026, 12, 3), OTHER, date(2026, 11, 28))], '베트남')
        self.assertEqual(found[(date(2026, 12, 1), PART, lot)], '')            # 그날 출하리스트가 없으면 비어 있다
        # 같은 품번·LOT이 그날 두 곳으로 나갔으면 곳마다 수량을 적는다
        CustomerShipListRow.objects.create(ship_date=day, part_no=PART, lot_date=lot, quantity=2000, destination='out')
        self.assertEqual(places()[(day, PART, lot)], '사외창고 2,000 · 송도공장 4,000')
        page = self.client.get(self.page_url, {'tab': 'info', 'hpart': PART})
        self.assertContains(page, '사외창고 2,000 · 송도공장 4,000')

    def test_excel_download_holds_every_matching_shipment(self):
        response = self.client.get(reverse('material:customer_shipping_excel'), {'tab': 'history', 'hpart': PART})
        sheet = openpyxl.load_workbook(BytesIO(response.content)).active
        rows = list(sheet.iter_rows(values_only=True))
        self.assertEqual(rows[0][:2], ('송장일자', '진영 품번'))
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2][1:3] + rows[2][5:10], (PART, 'RKC74-K0028', 6000, 3, 4, 6, 'AG2'))
        self.assertEqual(rows[0][10:12], ('도착처', '납품처'))
        # 조건 없이 부르면 내려받지 않고 화면으로 돌아간다
        self.assertEqual(self.client.get(reverse('material:customer_shipping_excel'), {'tab': 'history'}).status_code, 302)
