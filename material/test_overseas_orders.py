"""해외출하 현황: 해외 수주 올리기(파일·붙여넣기, 다시 올리면 고치기), 납품 내역과 짝지은 출하수량·상태 계산, 권한."""
from datetime import date
from io import BytesIO

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .customer_shipping import read_delivery_rows, save_delivery_rows
from .models import CustomerOverseasOrder, CustomerShipRecord
from .overseas_orders import overseas_status, read_order_rows, save_order_rows
from .test_customer_shipping import book, line, load

# 포털의 해외 수주 내역 머리글 (MASTER 파일 '해외출하' 시트와 같다)
ORDER_HEAD = ['수주번호', '수주항번', '품번', '품명', '업체품번', '포장정보', '검사방법', '단위', '수주량', '미입하량',
              '입하미입고량', '미납량', '입고요청일', '전체비고', '품목비고', '단가', 'BOX 수량', '봉지수량',
              'LifeTimeManager', '수입부품여부', '공급업체']


def order(order_no, order_line, part, qty, due, supplier_part=None):
    return [order_no, order_line, part, f'품명 {part}', supplier_part or part, None, '무검사', 'EA', qty, 0, 0, qty, due,
            'KSNA 자재발주 대응', None, 36.1, 2000, 2000, 'N', False, '주식회사 경신 송도공장']


def order_book(rows, sheet_name='Sheet1', extra_sheets=None):
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    for values in [ORDER_HEAD] + rows:
        sheet.append(values)
    for name, table in (extra_sheets or {}).items():
        other = workbook.create_sheet(name)
        for values in table:
            other.append(values)
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


ORDERS = [
    order('4501320200', '00010', 'EKC28-K0141', 6000, '2026-12-02'),
    order('4501320200', '00030', 'RKC74-K0028', 8000, '2026-12-02', supplier_part='5161-0439'),
    order('4501320201', '00010', 'EKC28-K0141', 6000, '2026-12-09'),
]


class OverseasOrderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='overseas-test', is_superuser=True)
        self.client.force_login(self.user)

    def ship(self, rows):
        _, parsed, _ = read_delivery_rows(load(book(rows)))
        save_delivery_rows(parsed, 'delivery.xlsx', self.user)

    def lines(self, state=''):
        return {(entry['order'].order_no, entry['order'].order_line): entry for entry in overseas_status(state)['lines']}

    def test_reads_order_rows_and_never_keeps_the_price(self):
        name, rows, problems = read_order_rows(load(order_book(ORDERS + [[None] * 21, ['4501320209', None, 'X', 'x', 'X']])))
        self.assertEqual((name, len(rows), problems), ('Sheet1', 3, [6]))       # 빈 줄은 넘기고, 칸이 빈 줄은 알려 준다
        first = rows[0]
        self.assertEqual((first['order_no'], first['order_line'], first['customer_part_no'], first['order_qty'],
                          first['due_date']), ('4501320200', '00010', 'EKC28-K0141', 6000, date(2026, 12, 2)))
        self.assertEqual(rows[1]['part_no'], '5161-0439')
        self.assertFalse(any('price' in key or '단가' in key for key in first))
        self.assertFalse(any('price' in field.name for field in CustomerOverseasOrder._meta.get_fields()))

    def test_master_file_reads_the_overseas_sheet_not_the_delivery_sheet(self):
        delivery = [line('5161-0439', 8000, '20261125', 'AG26116361', '000001', '20261130')]
        workbook = load(book(delivery, sheet_name='출하수량', extra_sheets={'해외출하': [ORDER_HEAD] + ORDERS}))
        name, rows, _ = read_order_rows(workbook)
        self.assertEqual((name, len(rows)), ('해외출하', 3))

    def test_status_follows_the_excel_rules(self):
        save_order_rows(read_order_rows(load(order_book(ORDERS)))[1], self.user)
        self.ship([
            # 4501320200-00010: 두 줄로 나눠 다 나감 → 출하완료
            line('EKC28-K0141', 4000, '20261120', 'AG26116361', '000001', '20261130', order='4501320200', order_line='00010'),
            line('EKC28-K0141', 2000, '20261121', 'AG26116361', '000002', '20261130', order='4501320200', order_line='00010'),
            # 4501320200-00030: 일부만, 송장 두 장 → 부분출하 (품번 칸은 고객 품번, 업체품번은 진영 품번)
            line('5161-0439', 3000, '20261120', 'AG26116361', '000003', '20261130', customer_part='RKC74-K0028',
                 order='4501320200', order_line='00030'),
            line('5161-0439', 1000, '20261122', 'AG26120181', '000001', '20261201', customer_part='RKC74-K0028',
                 order='4501320200', order_line='00030'),
            # 수주번호가 다른 같은 품번의 납품은 섞이지 않는다
            line('EKC28-K0141', 9999, '20261101', 'AG26100001', '000001', '20261105', order='4501000001', order_line='00010'),
        ])
        lines = self.lines()
        done, partial, untouched = lines[('4501320200', '00010')], lines[('4501320200', '00030')], lines[('4501320201', '00010')]
        self.assertEqual((done['shipped'], done['remaining'], done['percent'], done['state']), (6000, 0, 100, 'done'))
        self.assertEqual([number for number, _ in done['invoices']], ['AG26116361'])       # 같은 송장은 한 번만
        self.assertEqual((partial['shipped'], partial['remaining'], partial['percent'], partial['state']),
                         (4000, 4000, 50, 'partial'))
        self.assertEqual([number for number, _ in partial['invoices']], ['AG26116361', 'AG26120181'])
        self.assertEqual((untouched['shipped'], untouched['remaining'], untouched['state']), (0, 6000, 'open'))
        status = overseas_status()
        self.assertEqual((status['counts'], status['total']), ({'open': 1, 'partial': 1, 'done': 1}, 3))
        self.assertEqual((status['order_qty'], status['shipped'], status['remaining']), (20000, 10000, 10000))
        self.assertEqual(list(self.lines('partial')), [('4501320200', '00030')])

    def test_uploading_again_updates_instead_of_adding_twice(self):
        url = reverse('material:customer_overseas_upload')
        file = SimpleUploadedFile('overseas.xlsx', order_book(ORDERS).read())
        response = self.client.post(url, {'file': file}, follow=True)
        self.assertContains(response, '새로 등록 3건')
        changed = [list(row) for row in ORDERS]
        changed[2][8] = 9000                                                    # 수주량이 바뀌어 다시 내려받은 파일
        pasted = '\r\n'.join('\t'.join('' if cell is None else str(cell) for cell in row) for row in [ORDER_HEAD] + changed)
        response = self.client.post(url, {'pasted': pasted}, follow=True)
        self.assertContains(response, '새로 등록 0건, 내용이 달라져 고친 것 1건, 그대로인 것 2건')
        self.assertEqual(CustomerOverseasOrder.objects.count(), 3)
        self.assertEqual(CustomerOverseasOrder.objects.get(order_no='4501320201').order_qty, 9000)
        self.assertEqual(CustomerShipRecord.objects.count(), 0)                 # 납품 내역은 건드리지 않는다

    def test_tab_shows_orders_and_upload_refuses_a_delivery_file(self):
        save_order_rows(read_order_rows(load(order_book(ORDERS)))[1], self.user)
        page = self.client.get(reverse('material:customer_shipping'), {'tab': 'overseas'})
        self.assertContains(page, '해외출하 등록')
        self.assertContains(page, '4501320201')
        self.assertContains(page, '미출하 3')
        self.assertNotContains(page, '{#')
        wrong = SimpleUploadedFile('delivery.xlsx', book([line('A-1', 10, '20261125', 'AG1', '000001', '20261130')]).read())
        response = self.client.post(reverse('material:customer_overseas_upload'), {'file': wrong}, follow=True)
        self.assertContains(response, '해외 수주 표를 찾지 못했습니다')
        self.assertEqual(CustomerOverseasOrder.objects.count(), 3)

    def test_view_only_staff_cannot_register_or_remove(self):
        save_order_rows(read_order_rows(load(order_book(ORDERS)))[1], self.user)
        viewer = User.objects.create(username='overseas-viewer')
        viewer.profile.role = 'STAFF'
        viewer.profile.can_wms_customer_ship_view = True
        viewer.profile.save()
        self.client.force_login(viewer)
        page = self.client.get(reverse('material:customer_shipping'), {'tab': 'overseas'})
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'csOverseasModal')
        target = CustomerOverseasOrder.objects.first()
        self.client.post(reverse('material:customer_overseas_delete', args=[target.pk]))
        self.client.post(reverse('material:customer_overseas_upload'), {'pasted': 'x'})
        self.assertEqual(CustomerOverseasOrder.objects.count(), 3)
        self.client.force_login(self.user)
        self.client.post(reverse('material:customer_overseas_delete', args=[target.pk]))
        self.assertEqual(CustomerOverseasOrder.objects.count(), 2)
