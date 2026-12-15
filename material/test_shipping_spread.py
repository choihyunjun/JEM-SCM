"""전개용 출하리스트: 파렛트 번호 넣기·고치기, 도착처·파렛트별로 묶은 엑셀."""
from datetime import date
from io import BytesIO
from urllib.parse import quote

import openpyxl
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .customer_shipping import _items, shipping_list
from .models import CustomerShipItem, CustomerShipListClose, CustomerShipListRow
from .shipping_spread import spread_sections

DAY = date(2026, 12, 4)


class ShippingSpreadTests(TestCase):
    def setUp(self):
        self.editor = User.objects.create(username='spread-editor')
        self.editor.profile.can_wms_customer_ship_edit = True
        self.editor.profile.save()
        self.client.force_login(self.editor)
        for part_no, name, box, box_type in (('5061-0239', 'JOINT CAP', 8000, 'KCB-13호'),
                                             ('CKC1C-00200', 'RR COVER', 900, 'KCB-10호'),
                                             ('5161-0251', 'DOOR 22M TPA', 10000, 'KCB-06호')):
            CustomerShipItem.objects.create(customer_part_no=part_no, part_no=part_no, part_name=name, box_qty=box,
                                            box_type=box_type)
        self.add_url = reverse('material:customer_shipping_list_add')

    def add(self, part_no, boxes, lot_date='2026-12-01', **data):
        values = {'ship_date': DAY.isoformat(), 'part_no': part_no, 'lot_date': lot_date, 'boxes': str(boxes)}
        values.update(data)
        return self.client.post(self.add_url, values, follow=True)

    def sections(self):
        return {section['key']: section['rows'] for section in spread_sections(shipping_list(DAY, _items()))}

    def test_pallet_number_is_saved_with_the_row_and_kept_for_the_next_entry(self):
        response = self.add('5061-0239', 20, pallet_no='1')
        self.assertEqual(CustomerShipListRow.objects.get().pallet_no, 1)
        self.assertEqual(response.context['list_pallet'], '1')
        self.add('CKC1C-00200', 40)                                 # 비워도 된다
        self.assertIsNone(CustomerShipListRow.objects.get(part_no='CKC1C-00200').pallet_no)
        response = self.add('CKC1C-00200', 1, pallet_no='0')
        self.assertContains(response, '파렛트 번호는 1~99')
        self.assertEqual(CustomerShipListRow.objects.count(), 2)

    def test_pallet_number_can_be_changed_until_the_day_is_closed(self):
        self.add('5061-0239', 20, pallet_no='1')
        row = CustomerShipListRow.objects.get()
        url = reverse('material:customer_shipping_list_pallet', args=[row.pk])
        self.client.post(url, {'pallet_no': '3'})
        row.refresh_from_db()
        self.assertEqual(row.pallet_no, 3)
        self.client.post(url, {'pallet_no': ''})
        row.refresh_from_db()
        self.assertIsNone(row.pallet_no)
        CustomerShipListClose.objects.create(ship_date=DAY)
        response = self.client.post(url, {'pallet_no': '5'}, follow=True)
        self.assertContains(response, '마감되어 고칠 수 없습니다')
        row.refresh_from_db()
        self.assertIsNone(row.pallet_no)

    def test_rows_are_grouped_by_destination_and_pallet_and_lots_are_merged(self):
        self.add('CKC1C-00200', 40, pallet_no='2')
        self.add('5061-0239', 12, pallet_no='1')
        self.add('5061-0239', 8, lot_date='2026-12-02', pallet_no='1')          # 같은 파렛트의 다른 LOT → 한 줄로
        self.add('5161-0251', 3, pallet_no='3', destination='vietnam')
        self.add('5161-0251', 2, destination='songdo')                           # 파렛트 번호 없음 → 맨 아래
        sections = self.sections()
        self.assertEqual([(row['pallet'], row['part_no'], row['boxes'], row['box_type'], row['box_qty'])
                          for row in sections['out']],
                         [(1, '5061-0239', 20, 'KCB-13호', 8000), (2, 'CKC1C-00200', 40, 'KCB-10호', 900)])
        self.assertEqual([(row['pallet'], row['part_no'], row['boxes'], row['overseas']) for row in sections['songdo']],
                         [(3, '5161-0251', 3, True), (None, '5161-0251', 2, False)])

    def test_excel_download_follows_the_shared_sheet_form(self):
        self.add('5061-0239', 20, pallet_no='1')
        self.add('5161-0251', 3, pallet_no='3', destination='vietnam')
        excel = self.client.get(reverse('material:customer_shipping_excel'),
                                {'tab': 'list', 'date': DAY.isoformat(), 'form': 'spread'})
        self.assertIn(quote('경신_출하리스트_전개용_20261204.xlsx'), excel['Content-Disposition'])
        sheet = openpyxl.load_workbook(BytesIO(excel.content)).active
        self.assertEqual(sheet.title, '출하리스트(전개용)')
        self.assertIn('B2:G2', map(str, sheet.merged_cells.ranges))
        self.assertTrue(sheet['B2'].value.startswith('경신 (커넥터) 출하 리스트'))
        self.assertEqual(sheet['B4'].value, '■ 사외창고')
        self.assertEqual([cell.value for cell in sheet[5]][1:7], ['파렛트', '포장사양', '품번', '품명', 'SNP', '출하 박스수량'])
        self.assertEqual([cell.value for cell in sheet[6]][1:7], [1, 'KCB-13호', '5061-0239', 'JOINT CAP', 8000, 20])
        self.assertEqual(sheet['B7'].value, '■ 송도공장')
        self.assertEqual([cell.value for cell in sheet[9]][1:8], [3, 'KCB-06호', '5161-0251', 'DOOR 22M TPA', 10000, 3, '베트남'])
