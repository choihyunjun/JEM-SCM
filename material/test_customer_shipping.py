"""고객 출하 관리: 납품 내역 올리기(중복 제외), 출하리스트(검증·시리얼), 출하 정보 계산, 출하 현황 표, 권한, 재고 불변."""
import importlib
import zipfile
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from urllib.parse import quote

import openpyxl
from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from orders.models import Part
from .customer_shipping import (add_missing_items, erp_shipped, place_list_row, read_delivery_rows,
                                read_master_items, save_delivery_rows, shipping_list, shipping_matrix,
                                shipping_summary)
from .models import (CustomerShipItem, CustomerShipListRow, CustomerShipPendingUpload, CustomerShipRecord,
                     CustomerShipUpload, MaterialStock, MaterialTransaction, Warehouse)

HEAD = ['수주번호', '수주항번', '품번', '품명', '업체품번', '포장정보', '검사방법', '단위', '미납량', '예정수량', '납품수량',
        '단가', '납품금액', '제조 LOT', '비고', '전체비고', 'BOX 수량', '봉지수량', '입하일자', '송장번호', 'DeliverySeq',
        'LifeTimeManager', '송장일자', '수입부품여부', '공급업체']


def line(part, qty, lot, invoice, seq, invoice_date, customer_part=None, order='4501000001', order_line='00010'):
    return [order, order_line, customer_part or part, f'품명 {part}', part, None, '샘플링', 'EA', 0, qty, qty, 9.1,
            qty * 9, lot, None, '정규 발주', 2500, 500, None, invoice, seq, 'N', invoice_date, False, '주식회사 경신']


def book(rows, sheet_name='Sheet1', lead_column=False, extra_sheets=None):
    """포털 파일처럼 생긴 엑셀을 메모리에 만든다. lead_column=True면 왼쪽에 빈 열이 하나 더 있다."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    for values in [HEAD] + rows:
        sheet.append(([None] if lead_column else []) + values)
    for name, table in (extra_sheets or {}).items():
        other = workbook.create_sheet(name)
        for values in table:
            other.append(values)
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def load(buffer):
    return openpyxl.load_workbook(buffer, read_only=True, data_only=True)


def clip(rows, lead_column=False):
    """엑셀에서 칸을 복사했을 때 클립보드에 들어가는 글자처럼 만든다.

    칸은 탭, 줄은 CRLF로 나뉘고, 숫자는 화면에 보이는 쉼표 모양으로, 줄바꿈이 든 칸은 따옴표로 묶여 온다.
    """
    def cell(value):
        if value is None:
            return ''
        if isinstance(value, bool):
            return 'TRUE' if value else 'FALSE'
        if isinstance(value, int):
            return f' {value:,} '
        value = str(value)
        return '"' + value.replace('"', '""') + '"' if any(mark in value for mark in '\n\t"') else value

    return ''.join('\t'.join(([''] if lead_column else []) + [cell(value) for value in values]) + '\r\n'
                   for values in rows)


class ReadTests(TestCase):
    def test_reads_by_header_name_even_with_a_leading_blank_column_and_number_cells(self):
        rows = [line('RKC08-12202', 105000, 20261029, 'AG26121076', '000001', 20261204),
                line('RKC08-12202', 45000, '20261030', 'AG26121076', 2, '20261204')]
        name, parsed, problems = read_delivery_rows(load(book(rows, lead_column=True)))
        self.assertEqual((name, len(parsed), problems), ('Sheet1', 2, []))
        self.assertEqual(parsed[0]['lot_date'], date(2026, 10, 29))
        self.assertEqual(parsed[0]['invoice_date'], date(2026, 12, 4))
        self.assertEqual(parsed[1]['delivery_seq'], '000002')          # 숫자 2로 들어와도 같은 모양으로 맞춘다
        self.assertEqual(parsed[1]['quantity'], 45000)

    def test_master_file_uses_the_shipping_sheet_and_skips_blank_or_broken_lines(self):
        rows = [line('A-1', 100, '20260101', 'AG1', '000001', '20260102'),
                [None] * 25,                                            # 수식만 걸린 빈 줄
                line('A-1', 100, '20260101', '', '000002', '20260102'),  # 송장번호 없음 → 건너뜀
                line('A-1', 50, '20260103', 'AG2', '000001', '날짜아님')]
        buffer = book(rows, sheet_name='출하수량', extra_sheets={'기본정보': [['아무 표']]})
        name, parsed, problems = read_delivery_rows(load(buffer))
        self.assertEqual((name, len(parsed)), ('출하수량', 1))
        self.assertEqual(problems, [4, 5])

    def test_file_without_the_delivery_table_is_refused(self):
        workbook = openpyxl.Workbook()
        workbook.active.append(['품번', '수량'])
        buffer = BytesIO()
        workbook.save(buffer)
        buffer.seek(0)
        with self.assertRaises(ValueError):
            read_delivery_rows(load(buffer))

    def test_master_item_table_is_read_from_the_info_sheet(self):
        info = [[None] * 10, [None, '양산 일정', '품번', '부품품번', '품명', '박스포장 수량', '소포장 수량(비닐)',
                               '1박스 적입수(비닐)', 'BOX 최대 적재 단수', '박스종류'],
                [None, date(2025, 7, 20), 'CKC14-14008', '5061-0194', 'JOINT CAP', 15000, 5000, 3, 10, 'KCB-13호'],
                [None, '신규', 'CKC1D-K0021', 'CKC1D-K0021', 'DUST CAP', 400, 100, 4, 5, 'KCB-06호']]
        buffer = book([line('5061-0194', 1, '20260101', 'AG1', '000001', '20260102')], sheet_name='출하수량',
                      extra_sheets={'출하정보 (최종 LOT)': info})
        items = read_master_items(load(buffer))
        self.assertEqual([(i['customer_part_no'], i['part_no'], i['box_qty'], i['mass_production']) for i in items],
                         [('CKC14-14008', '5061-0194', 15000, '2025-07-20'), ('CKC1D-K0021', 'CKC1D-K0021', 400, '신규')])
        self.assertEqual(add_missing_items(items, None), 2)
        self.assertEqual(add_missing_items(items, None), 0)             # 이미 있는 품목은 손대지 않는다


class SaveTests(TestCase):
    def rows(self, lines):
        return read_delivery_rows(load(book(lines)))[1]

    def test_same_line_is_stored_once_and_overlapping_files_add_only_new_lines(self):
        first = [line('A-1', 100, '20260101', 'AG1', '000001', '20260102'),
                 line('A-1', 100, '20260101', 'AG1', '000001', '20260102'),     # 파일 안에서 두 번 붙은 같은 줄
                 line('A-1', 80, '20260101', 'AG1', '000001', '20260102')]      # 순번은 같아도 수량이 다르면 다른 줄
        upload = save_delivery_rows(self.rows(first), 'a.xlsx', None)
        self.assertEqual((upload.total_rows, upload.new_rows, upload.duplicate_rows), (3, 2, 1))
        second = first[:1] + [line('A-1', 30, '20260105', 'AG2', '000001', '20260106')]
        upload = save_delivery_rows(self.rows(second), 'b.xlsx', None)
        self.assertEqual((upload.new_rows, upload.duplicate_rows), (1, 1))
        self.assertEqual(CustomerShipRecord.objects.count(), 3)
        self.assertEqual((upload.first_invoice_date, upload.last_invoice_date), (date(2026, 1, 2), date(2026, 1, 6)))


class CalculationTests(TestCase):
    def setUp(self):
        self.item = CustomerShipItem.objects.create(customer_part_no='CKC14-14008', part_no='5061-0194',
                                                    part_name='JOINT CAP', box_qty=15000, sort_order=10)
        self.idle = CustomerShipItem.objects.create(customer_part_no='NEW-1', part_no='NEW-1', box_qty=100,
                                                    sort_order=20)
        self.upload = CustomerShipUpload.objects.create(file_name='t.xlsx')
        self.count = 0

    def ship(self, part, qty, lot, invoice_date):
        self.count += 1
        return CustomerShipRecord.objects.create(
            upload=self.upload, row_key=f'k{self.count}', part_no=part, quantity=qty, lot_no=lot.strftime('%Y%m%d'),
            lot_date=lot, invoice_no=f'AG{self.count}', delivery_seq='000001', invoice_date=invoice_date)

    def summary(self):
        rows, unknown = shipping_summary(list(CustomerShipItem.objects.all()))
        return {row['item'].part_no: row for row in rows}, unknown

    def test_last_lot_and_serial_follow_the_excel_rule(self):
        self.ship('5061-0194', 30000, date(2026, 10, 1), date(2026, 10, 2))
        self.ship('5061-0194', 15000, date(2026, 11, 3), date(2026, 11, 4))
        self.ship('5061-0194', 15000, date(2026, 11, 3), date(2026, 11, 5))
        self.ship('ZZ-9', 10, date(2026, 11, 3), date(2026, 11, 5))             # 기준정보에 없는 품번
        rows, unknown = self.summary()
        row = rows['5061-0194']
        self.assertEqual((row['total'], row['last_lot'], row['last_lot_qty'], row['last_serial']),
                         (60000, date(2026, 11, 3), 30000, 2))
        self.assertEqual(row['last_invoice'], date(2026, 11, 5))
        self.assertEqual(unknown, ['ZZ-9'])
        self.assertEqual((rows['NEW-1']['total'], rows['NEW-1']['state'], rows['NEW-1']['last_serial']),
                         (0, 'none', None))

    def test_partial_box_rounds_the_serial_up(self):
        self.ship('5061-0194', 15001, date(2026, 11, 3), date(2026, 11, 4))
        self.assertEqual(self.summary()[0]['5061-0194']['last_serial'], 2)

    def test_first_article_tag_counts_three_lots_and_restarts_after_a_design_change(self):
        self.ship('5061-0194', 100, date(2026, 5, 1), date(2026, 5, 2))
        self.ship('5061-0194', 100, date(2026, 5, 8), date(2026, 5, 9))
        row = self.summary()[0]['5061-0194']
        self.assertEqual((row['first_lot'], row['lots_since'], row['tag_left'], row['state']),
                         (date(2026, 5, 1), 2, 1, 'tag'))
        self.ship('5061-0194', 100, date(2026, 5, 15), date(2026, 5, 16))
        self.assertEqual(self.summary()[0]['5061-0194']['state'], 'done')
        self.item.design_change_date = date(2026, 6, 1)
        self.item.save()
        row = self.summary()[0]['5061-0194']
        self.assertEqual((row['state'], row['tag_left'], row['first_lot']), ('changed', 3, None))
        self.ship('5061-0194', 100, date(2026, 6, 3), date(2026, 6, 4))
        row = self.summary()[0]['5061-0194']
        self.assertEqual((row['first_lot'], row['lots_since'], row['tag_left']), (date(2026, 6, 3), 1, 2))

    def test_matrix_sums_by_invoice_date_for_day_and_month_views(self):
        self.ship('5061-0194', 100, date(2026, 10, 30), date(2026, 11, 2))
        self.ship('5061-0194', 50, date(2026, 10, 31), date(2026, 11, 2))
        self.ship('5061-0194', 70, date(2026, 11, 9), date(2026, 11, 10))
        self.ship('5061-0194', 999, date(2026, 9, 1), date(2026, 10, 31))        # 다른 달
        self.ship('ZZ-9', 5, date(2026, 11, 9), date(2026, 11, 10))
        items = list(CustomerShipItem.objects.all())
        day = shipping_matrix(items, date(2026, 11, 1))
        self.assertEqual(len(day['columns']), 30)
        first = day['rows'][0]
        self.assertEqual((first['cells'][1], first['cells'][9], first['total']), (150, 70, 220))
        self.assertEqual([row['part_no'] for row in day['rows']], ['5061-0194', 'NEW-1', 'ZZ-9'])
        self.assertEqual((day['totals'][9], day['grand_total']), (75, 225))
        only = shipping_matrix(items, date(2026, 11, 1), only_shipped=True)
        self.assertEqual(only['columns'], [date(2026, 11, 2), date(2026, 11, 10)])
        month = shipping_matrix(items, date(2026, 11, 1), view='month')
        self.assertEqual((month['columns'][0], month['columns'][-1]), (date(2025, 12, 1), date(2026, 11, 1)))
        self.assertEqual(month['rows'][0]['cells'][-2:], [999, 220])

    def test_menu_sits_under_production_planning_as_kyungshin_shipping(self):
        """메뉴는 업무포털(옛 생산현장 관리) > 생산기획팀 아래 '경신출하관리'다. WMS 메뉴에는 없고, 출하 권한만 있는 직원에게도 보인다."""
        self.client.force_login(User.objects.create(username='menu-test', is_superuser=True))
        link = f'href="{reverse("material:customer_shipping")}"'
        page = self.client.get(reverse('material:customer_shipping')).content.decode()
        self.assertIn('업무포털', page)                                      # 업무포털 쪽 메뉴가 그려진다
        self.assertIn('>경신출하관리</a>', page)
        self.assertIn('<title>경신출하관리', page.replace('\n', '').replace('<title> ', '<title>'))
        self.assertNotIn(link, self.client.get(reverse('material:dashboard')).content.decode())      # WMS 메뉴에서는 빠졌다
        self.assertIn(link, self.client.get(reverse('material:production_main')).content.decode())
        staff = User.objects.create(username='ship-only')
        staff.profile.role = 'STAFF'
        staff.profile.can_wms_customer_ship_view = True
        staff.profile.save()
        self.client.force_login(staff)
        page = self.client.get(reverse('material:customer_shipping')).content.decode()
        self.assertIn('>경신출하관리</a>', page)
        self.assertNotIn(reverse('material:market_price'), page)                 # 시세·환율은 그 권한이 있을 때만

    def test_matrix_for_a_chosen_date_range(self):
        """출하 현황 '기간 지정': 달을 넘는 기간도 날짜별로 보고, 뒤바뀐 날짜는 바로잡고, 너무 긴 기간은 잘라서 알린다."""
        self.ship('5061-0194', 100, date(2026, 10, 30), date(2026, 10, 30))
        self.ship('5061-0194', 70, date(2026, 11, 2), date(2026, 11, 3))
        self.ship('5061-0194', 999, date(2026, 11, 9), date(2026, 11, 10))       # 기간 밖
        items = list(CustomerShipItem.objects.all())
        chosen = shipping_matrix(items, date(2026, 11, 1), view='range', period=(date(2026, 10, 28), date(2026, 11, 4)))
        self.assertEqual((chosen['columns'][0], chosen['columns'][-1], len(chosen['columns'])),
                         (date(2026, 10, 28), date(2026, 11, 4), 8))
        self.assertEqual((chosen['rows'][0]['cells'][2], chosen['rows'][0]['cells'][6], chosen['grand_total']), (100, 70, 170))
        self.client.force_login(User.objects.create(username='range-test', is_superuser=True))
        url = reverse('material:customer_shipping')
        page = self.client.get(url, {'tab': 'status', 'view': 'range', 'from': '2026-11-04', 'to': '2026-10-28'})
        self.assertContains(page, '2026-10-28 ~ 2026-11-04 합계 <strong>170</strong>', html=False)
        self.assertContains(page, 'name="from"')
        self.assertContains(page, '10/30')
        self.assertNotContains(page, '까지만 보여 줍니다')
        only = self.client.get(url, {'tab': 'status', 'view': 'range', 'from': '2026-10-28', 'to': '2026-11-04', 'only': '1'})
        self.assertEqual(only.context['matrix']['columns'], [date(2026, 10, 30), date(2026, 11, 3)])
        long = self.client.get(url, {'tab': 'status', 'view': 'range', 'from': '2026-01-01', 'to': '2026-12-31'})
        self.assertEqual(len(long.context['matrix']['columns']), 92)
        self.assertContains(long, '92일까지 볼 수 있어서 2026-04-02까지만 보여 줍니다')
        empty = self.client.get(url, {'tab': 'status', 'view': 'range', 'month': '2026-11'})   # 날짜 없이 들어오면 그 달 전체
        self.assertEqual((empty.context['matrix']['first'], empty.context['matrix']['last']),
                         (date(2026, 11, 1), date(2026, 11, 30)))
        excel = self.client.get(reverse('material:customer_shipping_excel'),
                                {'tab': 'status', 'view': 'range', 'from': '2026-10-28', 'to': '2026-11-04'})
        sheet = openpyxl.load_workbook(BytesIO(excel.content)).active
        self.assertEqual([cell.value for cell in sheet[1]][5:], ['10/28', '10/29', '10/30', '10/31', '11/01', '11/02',
                                                                 '11/03', '11/04'])


class ErpShippedTests(TestCase):
    """출하 현황의 녹색 표시: 포털 납품을 ERP 고객출고(OUT_ERP 이력)와 품번·수량으로 짝짓는 규칙.

    2026-11-02는 월요일이다. ERP 출고일은 보통 송장일의 다음 영업일이다.
    """
    PART = '5061-0194'

    def setUp(self):
        self.item = CustomerShipItem.objects.create(customer_part_no='CKC14-14008', part_no=self.PART,
                                                    part_name='JOINT CAP', box_qty=15000, sort_order=10)
        self.part = Part.objects.create(part_no=self.PART, part_name='JOINT CAP')
        self.upload = CustomerShipUpload.objects.create(file_name='t.xlsx')
        self.count = 0

    def ship(self, qty, invoice_date, part=None):
        self.count += 1
        return CustomerShipRecord.objects.create(
            upload=self.upload, row_key=f'k{self.count}', part_no=part or self.PART, quantity=qty,
            lot_no=invoice_date.strftime('%Y%m%d'), lot_date=invoice_date, invoice_no=f'AG{self.count}',
            delivery_seq='000001', invoice_date=invoice_date)

    def erp_out(self, qty, day, hour=9, kind='OUT_ERP', part=None):
        self.count += 1
        moment = timezone.make_aware(datetime(day.year, day.month, day.day, hour, 10))
        return MaterialTransaction.objects.create(
            transaction_no=f'TRX-T{self.count:04d}', transaction_type=kind, date=moment, part=part or self.part,
            quantity=Decimal(-qty), erp_incoming_no=f'IS{self.count}-1', remark='ERP출고(물류창고→경신)')

    def matched(self):
        found, since = erp_shipped([self.PART])
        return {day: erp_day for (part_no, day), erp_day in found.items()}, since

    def test_next_workday_with_the_same_quantity_counts_as_shipped(self):
        self.ship(100, date(2026, 11, 2))
        self.ship(50, date(2026, 11, 2))                  # 같은 날 여러 줄은 합쳐서 본다
        self.erp_out(150, date(2026, 11, 3))
        self.ship(700, date(2026, 11, 6))                 # 금요일 → 다음 영업일은 월요일
        self.erp_out(400, date(2026, 11, 9))              # ERP가 같은 날 두 줄로 나눠 적어도 합쳐서 본다
        self.erp_out(300, date(2026, 11, 9))
        found, since = self.matched()
        self.assertEqual(found, {date(2026, 11, 2): date(2026, 11, 3), date(2026, 11, 6): date(2026, 11, 9)})
        self.assertEqual(since, date(2026, 11, 3))

    def test_erp_day_is_read_in_korean_time(self):
        self.ship(100, date(2026, 11, 2))
        self.erp_out(100, date(2026, 11, 3), hour=0)      # 한국 시각 0시대 = 협정 세계시로는 전날
        self.assertEqual(self.matched()[0], {date(2026, 11, 2): date(2026, 11, 3)})

    def test_missing_erp_day_does_not_shift_the_days_after_it(self):
        for day in (2, 3, 4):                             # 매일 같은 수량
            self.ship(1000, date(2026, 11, day))
        self.erp_out(1000, date(2026, 11, 3))
        self.erp_out(1000, date(2026, 11, 5))             # 11-03 출하분의 ERP 출고(11-04)만 없다
        self.assertEqual(self.matched()[0],
                         {date(2026, 11, 2): date(2026, 11, 3), date(2026, 11, 4): date(2026, 11, 5)})

    def test_one_erp_shipment_is_used_only_once(self):
        self.ship(1000, date(2026, 11, 2))
        self.ship(1000, date(2026, 11, 3))
        self.erp_out(1000, date(2026, 11, 3))
        self.assertEqual(self.matched()[0], {date(2026, 11, 2): date(2026, 11, 3)})

    def test_late_or_same_day_erp_shipment_counts_within_the_window(self):
        self.ship(500, date(2026, 11, 2))
        self.erp_out(500, date(2026, 11, 9))              # 7일 뒤: 인정
        self.ship(200, date(2026, 11, 10))
        self.erp_out(200, date(2026, 11, 10))             # 같은 날: 인정
        self.ship(300, date(2026, 11, 16))
        self.erp_out(300, date(2026, 11, 24))             # 8일 뒤: 인정하지 않는다
        self.ship(900, date(2026, 11, 18))
        self.erp_out(900, date(2026, 11, 17))             # 송장일보다 앞선 ERP 출고: 인정하지 않는다
        self.assertEqual(self.matched()[0],
                         {date(2026, 11, 2): date(2026, 11, 9), date(2026, 11, 10): date(2026, 11, 10)})

    def test_different_or_merged_quantity_is_not_marked(self):
        self.ship(1300, date(2026, 11, 2))
        self.ship(2600, date(2026, 11, 3))
        self.erp_out(3900, date(2026, 11, 4))             # ERP가 두 출하를 한 건으로 합쳐 등록
        self.ship(100, date(2026, 11, 9))
        self.erp_out(90, date(2026, 11, 10))
        self.assertEqual(self.matched()[0], {})

    def test_only_customer_shipment_history_of_that_part_counts(self):
        other = Part.objects.create(part_no='ZZ-9', part_name='다른 품목')
        self.ship(100, date(2026, 11, 2))
        self.erp_out(100, date(2026, 11, 3), kind='OUT_MANUAL')
        self.erp_out(100, date(2026, 11, 3), part=other)
        self.assertEqual(self.matched(), ({}, None))

    def test_shipments_before_the_first_erp_record_are_left_unmarked(self):
        self.ship(100, date(2026, 10, 1))
        self.ship(100, date(2026, 11, 2))
        self.erp_out(100, date(2026, 11, 3))
        found, since = self.matched()
        self.assertEqual((found, since), ({date(2026, 11, 2): date(2026, 11, 3)}, date(2026, 11, 3)))

    def test_matrix_marks_shipped_cells_and_counts_them(self):
        self.ship(100, date(2026, 11, 2))
        self.erp_out(100, date(2026, 11, 3))
        self.ship(70, date(2026, 11, 9))                  # ERP 출고 없음
        self.ship(40, date(2026, 10, 30))                 # 10월분: ERP 출고 자료(11-03~)보다 앞
        items = list(CustomerShipItem.objects.all())
        day = shipping_matrix(items, date(2026, 11, 1))
        row = day['rows'][0]
        self.assertEqual(row['cells'][1], 100)
        self.assertEqual((row['marks'][1], row['marks'][8]), ('ERP 출고 2026-11-03', ''))
        self.assertEqual(row['pairs'][1], (100, 'ERP 출고 2026-11-03'))
        self.assertEqual((day['erp_done'], day['erp_open'], day['erp_since']), (1, 1, date(2026, 11, 3)))
        month = shipping_matrix(items, date(2026, 11, 1), view='month')
        self.assertEqual(month['rows'][0]['marks'][-2:], ['', ''])      # 11월은 하루가 미처리라 녹색이 아니다
        self.erp_out(70, date(2026, 11, 10))
        month = shipping_matrix(items, date(2026, 11, 1), view='month')
        self.assertEqual(month['rows'][0]['marks'][-2:], ['', '이 달 출하 2일 모두 ERP 출고 처리'])
        self.assertEqual((month['erp_done'], month['erp_open'], month['erp_unknown']), (2, 0, True))

    def test_matrix_without_any_erp_record_marks_nothing(self):
        self.ship(100, date(2026, 11, 2))
        day = shipping_matrix(list(CustomerShipItem.objects.all()), date(2026, 11, 1))
        self.assertEqual((day['erp_since'], day['erp_done'], day['erp_open']), (None, 0, 0))
        self.assertEqual(set(day['rows'][0]['marks']), {''})

    def test_matrix_columns_get_one_shared_width(self):
        self.ship(100, date(2026, 11, 2))
        items = list(CustomerShipItem.objects.all())
        narrow = shipping_matrix(items, date(2026, 11, 1))['column_rem']
        self.ship(12345678, date(2026, 11, 3))
        wide = shipping_matrix(items, date(2026, 11, 1))['column_rem']
        self.assertGreater(wide, narrow)                  # 가장 긴 숫자가 들어갈 만큼 넓어진다

    def test_status_screen_shows_shipped_cells_in_green_and_reads_only(self):
        self.ship(100, date(2026, 11, 2))
        self.erp_out(100, date(2026, 11, 3))
        self.ship(70, date(2026, 11, 9))
        viewer = User.objects.create(username='viewer')
        viewer.profile.can_wms_customer_ship_view = True
        viewer.profile.save()
        self.client.force_login(viewer)
        before = MaterialTransaction.objects.count()
        response = self.client.get(reverse('material:customer_shipping'), {'tab': 'status', 'month': '2026-11'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="cs-num cs-erp-done" title="ERP 출고 2026-11-03">100</td>')
        self.assertContains(response, '<td class="cs-num">70</td>')
        self.assertContains(response, 'ERP 출고 처리 1건, 아직 1건')
        self.assertContains(response, '--cs-cols: 30;')
        self.assertEqual(MaterialTransaction.objects.count(), before)


class ScreenTests(TestCase):
    def setUp(self):
        self.url = reverse('material:customer_shipping')
        self.viewer = User.objects.create(username='viewer')
        self.viewer.profile.can_wms_customer_ship_view = True
        self.viewer.profile.save()
        self.editor = User.objects.create(username='editor')
        self.editor.profile.can_wms_customer_ship_edit = True
        self.editor.profile.save()

    def upload(self, lines, name='납품내역.xlsx'):
        data = book(lines).getvalue()
        return self.client.post(reverse('material:customer_shipping_upload'),
                                {'file': SimpleUploadedFile(name, data), 'tab': 'info'}, follow=True)

    def test_account_without_permission_cannot_open_the_screen(self):
        self.client.force_login(User.objects.create(username='nobody'))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('customer-shipping', response.url)

    def test_viewer_sees_every_tab_but_cannot_upload_or_edit(self):
        self.client.force_login(self.viewer)
        for tab in ('list', 'info', 'status', 'items', 'uploads'):
            self.assertEqual(self.client.get(self.url, {'tab': tab}).status_code, 200)
        self.assertNotContains(self.client.get(self.url), 'csUploadModal')
        self.upload([line('A-1', 100, '20260101', 'AG1', '000001', '20260102')])
        self.assertEqual(CustomerShipRecord.objects.count(), 0)
        self.client.post(reverse('material:customer_shipping_item_save'), {'part_no': 'A-1'})
        self.assertEqual(CustomerShipItem.objects.count(), 0)

    def test_upload_fills_the_screens_and_leaves_stock_untouched(self):
        part = Part.objects.create(part_no='A-1', part_name='완제품')
        warehouse = Warehouse.objects.create(code='2000', name='물류창고')
        MaterialStock.objects.create(warehouse=warehouse, part=part, quantity=500)
        before = (MaterialStock.objects.get().quantity, MaterialTransaction.objects.count())
        self.client.force_login(self.editor)
        response = self.upload([line('A-1', 100, '20261101', 'AG1', '000001', '20261102'),
                                line('A-1', 60, '20261108', 'AG2', '000001', '20261109')])
        self.assertContains(response, '새로 넣은 줄 2건')
        self.assertContains(response, '기준정보에 없는 품번이 1개')
        self.assertEqual((MaterialStock.objects.get().quantity, MaterialTransaction.objects.count()), before)
        self.client.post(reverse('material:customer_shipping_item_save'),
                         {'part_no': 'A-1', 'customer_part_no': 'CUST-1', 'part_name': '완제품', 'box_qty': '50'})
        response = self.client.get(self.url, {'tab': 'info'})
        self.assertContains(response, 'CUST-1')
        self.assertEqual(response.context['rows'][0]['last_serial'], 2)          # 60 ÷ 50 → 올림 2
        response = self.client.get(self.url, {'tab': 'status', 'month': '2026-11'})
        self.assertEqual(response.context['matrix']['grand_total'], 160)
        for tab in ('list', 'info', 'status'):
            excel = self.client.get(reverse('material:customer_shipping_excel'), {'tab': tab, 'month': '2026-11'})
            self.assertEqual(excel.status_code, 200)
            self.assertIn('spreadsheetml', excel['Content-Type'])

    def test_wrong_file_type_is_refused_with_a_message(self):
        self.client.force_login(self.editor)
        response = self.client.post(reverse('material:customer_shipping_upload'),
                                    {'file': SimpleUploadedFile('a.csv', b'x')}, follow=True)
        self.assertContains(response, '엑셀 파일(.xlsx, .xlsm)만')
        self.assertEqual(CustomerShipUpload.objects.count(), 0)

    def test_only_the_latest_upload_can_be_cancelled(self):
        self.client.force_login(self.editor)
        self.upload([line('A-1', 100, '20260101', 'AG1', '000001', '20260102')], 'first.xlsx')
        self.upload([line('A-1', 30, '20260105', 'AG2', '000001', '20260106')], 'second.xlsx')
        first, second = CustomerShipUpload.objects.order_by('id')
        self.client.post(reverse('material:customer_shipping_upload_cancel', args=[first.pk]))
        self.assertEqual(CustomerShipRecord.objects.count(), 2)
        self.client.post(reverse('material:customer_shipping_upload_cancel', args=[second.pk]))
        self.assertEqual(list(CustomerShipRecord.objects.values_list('invoice_no', flat=True)), ['AG1'])

    def test_item_edit_rejects_a_duplicate_part_number_and_delete_keeps_records(self):
        self.client.force_login(self.editor)
        save = reverse('material:customer_shipping_item_save')
        self.client.post(save, {'part_no': 'A-1', 'box_qty': '10'})
        self.client.post(save, {'part_no': 'A-1', 'box_qty': '99'})
        self.assertEqual(list(CustomerShipItem.objects.values_list('part_no', 'box_qty')), [('A-1', 10)])
        item = CustomerShipItem.objects.get()
        self.client.post(save, {'item_id': item.pk, 'part_no': 'A-1', 'box_qty': '20',
                                'design_change_date': '2026-06-01'})
        item.refresh_from_db()
        self.assertEqual((item.box_qty, item.design_change_date), (20, date(2026, 6, 1)))
        self.upload([line('A-1', 100, '20260101', 'AG1', '000001', '20260102')])
        self.client.post(reverse('material:customer_shipping_item_delete', args=[item.pk]))
        self.assertEqual((CustomerShipItem.objects.count(), CustomerShipRecord.objects.count()), (0, 1))


class ListTests(TestCase):
    """출하리스트: 엑셀 '경신 출하리스트'의 검증·박스 수·시리얼·초물 규칙."""
    DAY = date(2026, 12, 4)

    def setUp(self):
        self.item = CustomerShipItem.objects.create(customer_part_no='RKC08-12202', part_no='RKC08-12202',
                                                    part_name='TPA', box_qty=2500, sort_order=10)
        self.upload = CustomerShipUpload.objects.create(file_name='t.xlsx')
        self.count = 0
        # 12-03까지의 납품 내역: LOT 10-29로 11박스가 이미 나갔다
        self.ship(27500, date(2026, 10, 29), date(2026, 12, 3))

    def ship(self, qty, lot, invoice_date, part='RKC08-12202'):
        self.count += 1
        return CustomerShipRecord.objects.create(
            upload=self.upload, row_key=f'k{self.count}', part_no=part, quantity=qty, lot_no=lot.strftime('%Y%m%d'),
            lot_date=lot, invoice_no=f'AG{self.count}', delivery_seq='000001', invoice_date=invoice_date)

    def plan(self, qty, lot, day=None, part='RKC08-12202'):
        return CustomerShipListRow.objects.create(ship_date=day or self.DAY, part_no=part, lot_date=lot, quantity=qty)

    def lines(self, day=None):
        return shipping_list(day or self.DAY, list(CustomerShipItem.objects.all()))

    @staticmethod
    def brief(line):
        return (line['new_lot'], line['boxes'], line['serial_start'], line['serial_end'])

    def test_same_lot_continues_the_serial_and_a_new_lot_starts_from_one(self):
        self.plan(105000, date(2026, 10, 29))                   # 엑셀 예시 그대로: 완료, 42박스, 12~53
        self.plan(45000, date(2026, 10, 30))                    # 새 LOT: 샘플제출 필요, 18박스, 1~18
        first, second = self.lines()['lines']
        self.assertEqual(self.brief(first), (False, 42, 12, 53))
        self.assertEqual(self.brief(second), (True, 18, 1, 18))
        self.assertEqual((first['lot_text'], first['fifo_lot'], second['fifo_lot']), ('20261029', None, None))

    def test_rows_above_feed_the_rows_below_and_deleting_recalculates(self):
        top = self.plan(45000, date(2026, 10, 30))
        self.plan(5000, date(2026, 10, 30))                     # 같은 LOT을 한 번 더 → 19번부터 이어진다
        result = self.lines()
        self.assertEqual([self.brief(line) for line in result['lines']], [(True, 18, 1, 18), (False, 2, 19, 20)])
        self.assertEqual((result['total_quantity'], result['total_boxes'], result['sample_count']), (50000, 20, 1))
        top.delete()
        self.assertEqual([self.brief(line) for line in self.lines()['lines']], [(True, 2, 1, 2)])

    def test_older_lot_after_a_later_one_is_flagged_as_fifo_warning(self):
        self.plan(45000, date(2026, 10, 30))
        self.plan(2500, date(2026, 10, 28))                     # 10-29·10-30이 이미 나갔는데 10-28
        self.plan(2500, date(2026, 10, 29))                     # 10-30이 나간 뒤의 10-29 → 경고, 번호는 이어서
        _first, older, back = self.lines()['lines']
        self.assertEqual((older['fifo_lot'], self.brief(older)), (date(2026, 10, 30), (True, 1, 1, 1)))
        self.assertEqual((back['fifo_lot'], self.brief(back)), (date(2026, 10, 30), (False, 1, 12, 12)))
        self.assertEqual(self.lines()['fifo_count'], 2)

    def placed(self, day=None):
        rows = CustomerShipListRow.objects.filter(ship_date=day or self.DAY).order_by('position', 'id')
        return [(row.part_no, row.lot_date.strftime('%m-%d'), row.position) for row in rows]

    def test_new_row_goes_next_to_the_same_part_even_when_older_rows_have_no_place_number(self):
        self.plan(2500, date(2026, 10, 30))                     # 자리 번호 없이(0) 들어 있던 줄들
        self.plan(100, date(2026, 12, 1), part='ZZ-9')
        place_list_row(self.plan(2500, date(2026, 11, 2)))
        place_list_row(self.plan(2500, date(2026, 10, 29)))     # 가장 이른 LOT → 같은 품번 줄들의 맨 위
        self.assertEqual(self.placed(), [('RKC08-12202', '10-29', 1), ('RKC08-12202', '10-30', 2),
                                         ('RKC08-12202', '11-02', 3), ('ZZ-9', '12-01', 4)])

    def test_migration_groups_existing_rows_by_part_and_lot(self):
        self.plan(100, date(2026, 12, 1), part='AA')
        self.plan(100, date(2026, 10, 2), part='BB')
        self.plan(100, date(2026, 11, 3), part='CC')
        self.plan(100, date(2026, 10, 8), part='BB')            # 뺐다가 다시 넣어 맨 아래에 붙어 있던 줄
        self.plan(100, date(2026, 10, 1), part='BB')
        self.plan(100, date(2026, 10, 8), part='BB', day=date(2026, 12, 5))    # 다른 날은 따로 센다
        migration = importlib.import_module('material.migrations.0074_customer_ship_list_position')
        migration.place_rows(django_apps, None)
        self.assertEqual(self.placed(), [('AA', '12-01', 1), ('BB', '10-01', 2), ('BB', '10-02', 3), ('BB', '10-08', 4),
                                         ('CC', '11-03', 5)])
        self.assertEqual(self.placed(date(2026, 12, 5)), [('BB', '10-08', 1)])

    def test_partial_box_counts_as_a_box(self):
        self.plan(2501, date(2026, 10, 30))
        line = self.lines()['lines'][0]
        self.assertEqual((line['boxes'], line['loose'], line['serial_end']), (2, 1, 2))

    def test_earlier_list_counts_until_its_invoice_is_uploaded_and_is_not_counted_twice(self):
        self.plan(45000, date(2026, 10, 30))                                # 12-04 리스트 (송장은 아직 안 올림)
        self.plan(5000, date(2026, 10, 30), day=date(2026, 12, 7))          # 12-07 리스트
        monday = self.lines(date(2026, 12, 7))
        self.assertEqual((monday['covered'], monday['carried']), (date(2026, 12, 3), [self.DAY]))
        self.assertEqual(self.brief(monday['lines'][0]), (False, 2, 19, 20))
        self.ship(45000, date(2026, 10, 30), self.DAY)                      # 12-04 송장을 올렸다
        monday = self.lines(date(2026, 12, 7))
        self.assertEqual((monday['covered'], monday['carried']), (self.DAY, []))
        self.assertEqual(self.brief(monday['lines'][0]), (False, 2, 19, 20))
        friday = self.lines()                                               # 그날 리스트는 그날 송장에 흔들리지 않는다
        self.assertEqual(self.brief(friday['lines'][0]), (True, 18, 1, 18))
        self.assertEqual((friday['has_invoice'], friday['lines'][0]['invoice']['state']), (True, 'same'))

    def test_first_article_marks_three_lots_and_restarts_after_a_design_change(self):
        CustomerShipItem.objects.create(customer_part_no='NEW-1', part_no='NEW-1', box_qty=100, sort_order=20)
        self.plan(100, date(2026, 12, 1), part='NEW-1')                     # 출하 이력 없음 → 초물
        self.plan(100, date(2026, 12, 2), part='NEW-1')
        self.plan(100, date(2026, 12, 3), part='NEW-1')
        self.plan(100, date(2026, 12, 4), part='NEW-1')                     # 네 번째 LOT → 이상없음
        self.plan(2500, date(2026, 10, 30))                                 # 두 번째 LOT → 표식 2/3
        new = [(line['first_article'], line['tag_order']) for line in self.lines()['lines'][:4]]
        self.assertEqual(new, [(True, 1), (False, 2), (False, 3), (False, 0)])
        self.assertEqual(self.lines()['lines'][4]['tag_order'], 2)
        self.item.design_change_date = date(2026, 11, 1)
        self.item.save()
        self.plan(2500, date(2026, 11, 5))                                  # 설변 뒤 첫 LOT → 다시 초물
        changed = self.lines()['lines']
        self.assertEqual((changed[4]['tag_order'], changed[5]['first_article'], changed[5]['tag_order']), (0, True, 1))

    def test_invoice_of_the_day_is_compared_by_part_lot_and_quantity(self):
        self.plan(105000, date(2026, 10, 29))
        self.plan(45000, date(2026, 10, 30))
        self.plan(2500, date(2026, 11, 2))
        self.assertEqual(self.lines()['has_invoice'], False)
        self.ship(105000, date(2026, 10, 29), self.DAY)
        self.ship(40000, date(2026, 10, 30), self.DAY)                      # 수량이 다르다
        self.ship(300, date(2026, 12, 1), self.DAY, part='ZZ-9')            # 리스트에 없는 송장 줄
        result = self.lines()
        self.assertEqual([line['invoice']['state'] for line in result['lines']], ['same', 'differ', 'missing'])
        self.assertEqual(result['lines'][1]['invoice']['quantity'], 40000)
        self.assertEqual([(e['part_no'], e['quantity']) for e in result['invoice_extra']], [('ZZ-9', 300)])
        self.assertEqual(result['invoice_problems'], 3)


class ListScreenTests(TestCase):
    def setUp(self):
        self.url = reverse('material:customer_shipping')
        self.add_url = reverse('material:customer_shipping_list_add')
        self.editor = User.objects.create(username='editor')
        self.editor.profile.can_wms_customer_ship_edit = True
        self.editor.profile.save()
        self.viewer = User.objects.create(username='viewer')
        self.viewer.profile.can_wms_customer_ship_view = True
        self.viewer.profile.save()
        CustomerShipItem.objects.create(customer_part_no='CKC14-14008', part_no='5061-0194', part_name='JOINT CAP',
                                        box_qty=15000, sort_order=10)
        CustomerShipItem.objects.create(customer_part_no='NOBOX', part_no='NOBOX', box_qty=0, sort_order=20)
        upload = CustomerShipUpload.objects.create(file_name='t.xlsx')
        CustomerShipRecord.objects.create(upload=upload, row_key='k1', part_no='5061-0194', quantity=30000,
                                          lot_no='20261201', lot_date=date(2026, 12, 1), invoice_no='AG1',
                                          delivery_seq='000001', invoice_date=date(2026, 12, 3))

    def add(self, **data):
        values = {'ship_date': '2026-12-04', 'part_no': '5061-0194', 'lot_date': '2026-12-01', 'boxes': '3'}
        values.update(data)
        return self.client.post(self.add_url, values, follow=True)

    def test_adding_with_a_box_count_fills_the_list_and_leaves_stock_untouched(self):
        part = Part.objects.create(part_no='5061-0194', part_name='완제품')
        MaterialStock.objects.create(warehouse=Warehouse.objects.create(code='2000', name='물류창고'), part=part,
                                     quantity=500)
        before = (MaterialStock.objects.get().quantity, MaterialTransaction.objects.count())
        self.client.force_login(self.editor)
        response = self.add()
        self.assertContains(response, '45,000개를 넣었습니다')
        self.assertContains(response, '시리얼 3~5')
        self.assertEqual(response.context['ship_date'], date(2026, 12, 4))       # 넣은 날짜의 리스트로 돌아온다
        line = response.context['ship']['lines'][0]
        self.assertEqual((line['row'].quantity, line['new_lot'], line['serial_start'], line['serial_end']),
                         (45000, False, 3, 5))
        response = self.add(part_no='CKC14-14008', lot_date='2026-12-03', boxes='', quantity='15,000')
        self.assertContains(response, '샘플제출 필요')                            # 고객 품번으로 넣어도 진영 품번으로 저장
        self.assertEqual(list(CustomerShipListRow.objects.values_list('part_no', 'quantity')),
                         [('5061-0194', 45000), ('5061-0194', 15000)])
        self.assertEqual((MaterialStock.objects.get().quantity, MaterialTransaction.objects.count()), before)

    def test_destination_defaults_to_the_item_setting_and_can_be_changed_per_row(self):
        self.client.force_login(self.editor)
        self.client.post(reverse('material:customer_shipping_item_save'),
                         {'item_id': CustomerShipItem.objects.get(part_no='5061-0194').pk, 'part_no': '5061-0194',
                          'customer_part_no': 'CKC14-14008', 'box_qty': '15000', 'destination': 'songdo'})
        self.add()                                              # 도착처를 안 보내면 품목의 기본값
        self.add(destination='vietnam')
        self.add(destination='out')
        response = self.add(destination='어딘가')               # 모르는 값도 기본값으로
        self.assertEqual(list(CustomerShipListRow.objects.order_by('id').values_list('destination', flat=True)),
                         ['songdo', 'vietnam', 'out', 'songdo'])
        self.assertContains(response, 'cs-dest-songdo')
        self.assertContains(response, '(송도공장)')

    def test_excel_download_keeps_the_shipping_list_form(self):
        self.client.force_login(self.editor)
        self.add(destination='songdo')                          # 나간 적 있는 LOT 3박스
        self.add(lot_date='2026-12-03', boxes='1', destination='vietnam')       # 새 LOT
        self.add(lot_date='2026-12-03', boxes='1')              # 사외창고
        excel = self.client.get(reverse('material:customer_shipping_excel'), {'tab': 'list', 'date': '2026-12-04'})
        self.assertIn('spreadsheetml', excel['Content-Type'])
        sheet = openpyxl.load_workbook(BytesIO(excel.content)).active

        def fill(coordinate):
            cell = sheet[coordinate]
            return cell.fill.fgColor.rgb[-6:] if cell.fill.fill_type else None

        self.assertEqual((sheet['A1'].value, sheet['A1'].font.sz, 'A1:I1' in map(str, sheet.merged_cells.ranges)),
                         ('경신 출하리스트', 18, True))
        self.assertEqual([cell.value for cell in sheet[2]],
                         ['부품품번', 'LOT', '검증', '수량', '라벨발행\n(박스수량)', '시리얼(시작)', '시리얼(종료)', '초물여부',
                          'LOT 변환'])
        self.assertEqual((fill('A2'), sheet['A2'].font.color.rgb[-6:]), ('C00000', 'FFFFFF'))
        self.assertEqual([cell.value for cell in sheet[3]][2:],
                         ['샘플제출 완료', 45000, 3, 3, 5, '초물 표식 1/3', '20261201'])           # LOT이 아직 1개
        self.assertEqual((sheet['A3'].value, sheet['B3'].value.date(), sheet['B3'].number_format),
                         ('5061-0194', date(2026, 12, 1), 'yyyy-mm-dd'))
        self.assertEqual([fill('D3'), fill('D4'), fill('D5')], ['B5E6A2', 'F6C6AD', None])       # 송도·베트남·사외창고
        self.assertEqual([fill('C3'), fill('C4'), fill('E3'), fill('A3')], ['F2F2F2', 'FFC7CE', 'F2F2F2', None])
        self.assertEqual((sheet['C4'].value, sheet['F4'].value, sheet['G4'].value, sheet['F5'].value),
                         ('샘플제출 필요', 1, 1, 2))
        self.assertEqual((sheet['A37'].value, sheet['A37'].border.left.style, fill('I37')), (None, 'thin', 'F2F2F2'))
        self.assertIn('출하일 2026-12-04', sheet['A39'].value)
        with zipfile.ZipFile(BytesIO(excel.content)) as archive:           # LOT 변환 칸의 초록 삼각형을 끈 설정
            self.assertIn(b'<ignoredError sqref="I3:I37" numberStoredAsText="1"/>',
                          archive.read('xl/worksheets/sheet1.xml'))

    def test_excel_download_in_the_check_form_adds_the_check_columns_and_the_check_sheet(self):
        self.client.force_login(self.editor)
        self.add(destination='songdo')
        self.add(lot_date='2026-12-03', boxes='1')
        url = reverse('material:customer_shipping_excel')
        excel = self.client.get(url, {'tab': 'list', 'date': '2026-12-04', 'form': 'check'})
        self.assertIn(quote('경신_출하리스트_검증양식_20261204.xlsx'), excel['Content-Disposition'])
        workbook = openpyxl.load_workbook(BytesIO(excel.content))
        self.assertEqual(workbook.sheetnames, ['출하리스트', '검증'])
        sheet, check = workbook['출하리스트'], workbook['검증']

        def fill(cell):
            return cell.fill.fgColor.rgb[-6:] if cell.fill.fill_type else None

        # 왼쪽은 일반 출하리스트 양식 그대로
        self.assertEqual((sheet['A1'].value, sheet['A2'].value, sheet['I2'].value), ('경신 출하리스트', '부품품번', 'LOT 변환'))
        self.assertEqual([cell.value for cell in sheet[3]][:9][2:], ['샘플제출 완료', 45000, 3, 3, 5, '초물 표식 1/3', '20261201'])
        # 오른쪽 대조 칸: 리스트 3번째 줄 ↔ 검증 시트 2번째 줄
        self.assertEqual([sheet.cell(2, column).value for column in range(10, 18)],
                         [None, None, '품번', None, '수량', None, 'LOT', None])
        self.assertTrue({'L2:M2', 'N2:O2', 'P2:Q2'} <= set(map(str, sheet.merged_cells.ranges)))
        self.assertEqual((fill(sheet['L2']), fill(sheet['L3']), fill(sheet['M3'])), ('C00000', '747474', None))
        self.assertEqual(sheet['L3'].value, '=IF(검증!F2="","미입력",검증!F2)')
        self.assertEqual(sheet['M3'].value, '=IF($L3="미입력","",IF(A3="","불일치",IF($L3&""=A3&"","일치","불일치")))')
        self.assertEqual(sheet['N4'].value, '=IF(검증!K3="","미입력",검증!K3)')
        self.assertEqual(sheet['O4'].value,
                         '=IF($N4="미입력","",IF(D4="","불일치",IF(IFERROR($N4*1=D4*1,FALSE),"일치","불일치")))')
        self.assertEqual(sheet['P37'].value, '=IF(검증!O36="","미입력",검증!O36)')     # 빈 줄까지 양식 35줄 모두
        self.assertEqual(sheet['Q37'].value, '=IF($P37="미입력","",IF(I37="","불일치",IF($P37&""=I37&"","일치","불일치")))')
        self.assertIsNone(sheet['L38'].value)
        marked = {str(rng.sqref): [rule.formula for rule in rules]
                  for rng, rules in sheet.conditional_formatting._cf_rules.items()}
        self.assertEqual(marked, {'M3:M37': [['"불일치"']], 'O3:O37': [['"불일치"']], 'Q3:Q37': [['"불일치"']]})
        self.assertIn("'검증' 시트", sheet['A40'].value)
        with zipfile.ZipFile(BytesIO(excel.content)) as archive:           # 초록 삼각형 끄기는 그대로, 파일 구조의 맨 끝에
            first = archive.read('xl/worksheets/sheet1.xml')
        self.assertTrue(first.endswith(b'<ignoredErrors><ignoredError sqref="I3:I37" numberStoredAsText="1"/>'
                                       b'</ignoredErrors></worksheet>'))
        self.assertLess(first.index(b'<conditionalFormatting'), first.index(b'<ignoredErrors'))
        # 검증 시트: 포털 납품 내역과 같은 머리글이 B열부터, 자료는 비어 있다
        self.assertEqual([cell.value for cell in check[1]][:26], [None] + HEAD)
        self.assertEqual([fill(check[ref]) for ref in ('B1', 'K1', 'O1', 'P1')], ['F5F5F5', 'FFFFE0', 'FFFFE0', 'FFFFE0'])
        self.assertEqual((check['AB1'].value, check['K2'].number_format, check['B2'].value, check.max_row),
                         ('=IF(X2="","",X2)', '#,##0', None, 36))

        # 전산 자료를 붙여넣은 이 파일을 그대로 올려도 납품 내역으로 읽힌다
        for row_no, values in enumerate([line('5061-0194', 45000, '20261201', 'AG26120401', '000001', '20261204'),
                                         line('5061-0194', 15000, '20261203', 'AG26120401', '000002', '20261204')], 2):
            for column, value in enumerate(values, 2):
                check.cell(row_no, column, value)
        buffer = BytesIO()
        workbook.save(buffer)
        buffer.seek(0)
        sheet_name, rows, problems = read_delivery_rows(load(buffer))
        self.assertEqual((sheet_name, problems, [(row['part_no'], row['quantity'], row['lot_no']) for row in rows]),
                         ('검증', [], [('5061-0194', 45000, '20261201'), ('5061-0194', 15000, '20261203')]))

        # 일반 양식은 그대로 한 시트
        plain = openpyxl.load_workbook(BytesIO(self.client.get(url, {'tab': 'list', 'date': '2026-12-04'}).content))
        self.assertEqual((plain.sheetnames, plain.active['L2'].value, plain.active['A40'].value), (['출하리스트'], None, None))

    def test_excel_button_offers_the_check_form_and_the_plain_form(self):
        self.client.force_login(self.editor)
        response = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-04'})
        base = reverse('material:customer_shipping_excel') + '?tab=list&amp;date=2026-12-04'
        html = response.content.decode().replace('&date=', '&amp;date=').replace('&form=', '&amp;form=')
        self.assertIn(f'href="{base}&amp;form=check"', html)
        self.assertIn(f'href="{base}"', html)
        self.assertContains(response, '검증 양식 받기')
        self.assertContains(response, '일반 출하리스트 받기')
        self.assertContains(response, 'data-bs-toggle="dropdown"')

    def test_wrong_input_is_refused_with_a_message(self):
        self.client.force_login(self.editor)
        for data, text in (({'part_no': 'NOPE'}, '기준정보에 없는 품번'),
                           ({'part_no': 'NOBOX'}, '박스 포장수량이 없어'),
                           ({'lot_date': '2026-12-05'}, '출하일 2026-12-04보다 늦습니다'),
                           ({'lot_date': ''}, 'LOT(제조일)을 날짜로'),
                           ({'boxes': '', 'quantity': '100.5'}, '1 이상의 정수'),
                           ({'boxes': '0'}, '1 이상의 정수'),
                           ({'boxes': '', 'quantity': ''}, '1 이상의 정수')):
            self.assertContains(self.add(**data), text)
        self.assertEqual(CustomerShipListRow.objects.count(), 0)

    def form(self, response):
        """다시 그린 입력 칸에 남은 값: (품번, 고른 도착처, 도착처 유지 표시, 커서가 놓이는 칸)."""
        html = response.content.decode()
        part = html.split('id="csListPart" value="', 1)[1].split('"', 1)[0]
        select = html.split('id="csListDest"', 1)[1].split('</select>', 1)[0]
        chosen = [piece.rsplit('value="', 1)[1].split('"', 1)[0] for piece in select.split(' selected>')[:-1]]
        keep = select.split('data-keep="', 1)[1].split('"', 1)[0]
        focus = 'lot' if 'id="csListLot"' in html and ' autofocus>' in html.split('id="csListLot"', 1)[1].split('\n', 1)[0] \
            else 'part'
        return part, chosen, keep, focus

    def test_after_adding_the_part_and_destination_stay_in_the_form(self):
        self.client.force_login(self.editor)
        fresh = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-04'})
        self.assertEqual(self.form(fresh), ('', [], '', 'part'))           # 그 날 첫 줄: 비어 있고 도착처도 정해지지 않음
        response = self.add(destination='vietnam')
        self.assertEqual(response.redirect_chain[-1][0],
                         self.url + '?tab=list&date=2026-12-04&part=5061-0194&dest=vietnam')
        self.assertEqual(self.form(response), ('5061-0194', ['vietnam'], '1', 'lot'))
        response = self.add(part_no='CKC14-14008', destination='songdo')   # 고객 품번으로 넣어도 진영 품번이 남는다
        self.assertEqual(self.form(response), ('5061-0194', ['songdo'], '1', 'lot'))

    def test_destination_follows_the_last_row_of_that_day_when_the_list_is_opened_again(self):
        self.client.force_login(self.editor)
        self.add(destination='songdo')
        self.add(destination='vietnam')
        again = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-04'})
        self.assertEqual(self.form(again), ('', ['vietnam'], '1', 'part'))  # 품번은 방금 넣었을 때만 남는다
        other = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-05'})
        self.assertEqual(self.form(other), ('', [], '', 'part'))            # 다른 날은 그 날의 첫 줄부터 다시
        odd = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-05', 'part': 'NOPE"><b>', 'dest': 'x'})
        self.assertEqual(self.form(odd), ('', [], '', 'part'))              # 모르는 값은 버린다
        self.assertNotContains(odd, '<b>')

    def test_refused_input_keeps_the_part_and_destination_that_were_typed(self):
        self.client.force_login(self.editor)
        response = self.add(destination='vietnam', boxes='0')
        self.assertContains(response, '1 이상의 정수')
        self.assertEqual(self.form(response), ('5061-0194', ['vietnam'], '1', 'lot'))
        response = self.add(part_no='NOPE', destination='vietnam')
        self.assertEqual(self.form(response), ('', [], '', 'part'))         # 없는 품번은 남기지 않는다
        self.assertEqual(CustomerShipListRow.objects.count(), 0)

    def test_part_field_uses_the_search_menu_instead_of_the_browser_list(self):
        self.client.force_login(self.editor)
        response = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-04'})
        self.assertContains(response, 'ErpSearchPick.attach(partInput')     # 검색 목록은 공용 검색 기능이 그린다
        self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
        self.assertNotContains(response, 'csListPartMenu')                  # 이 화면에 따로 만들어 둔 목록은 남기지 않는다
        self.assertNotContains(response, 'list="csListParts"')              # 브라우저 기본 목록은 붙이지 않는다
        self.assertContains(response, 'data-customer-part-no="CKC14-14008"')  # 검색 목록의 자료는 그대로

    def order(self):
        rows = CustomerShipListRow.objects.filter(ship_date='2026-12-04').order_by('position', 'id')
        return [(row.part_no, row.lot_date.strftime('%m-%d')) for row in rows]

    def more_items(self):
        for sort_order, part_no in enumerate(('P2', 'P3', 'P4'), start=3):
            CustomerShipItem.objects.create(customer_part_no=part_no, part_no=part_no, box_qty=100,
                                            sort_order=sort_order * 10)

    def remove(self, part_no, lot):
        row = CustomerShipListRow.objects.get(ship_date='2026-12-04', part_no=part_no, lot_date=lot)
        return self.client.post(reverse('material:customer_shipping_list_delete', args=[row.pk]), follow=True)

    def test_older_lot_than_one_already_shipped_is_refused(self):
        self.client.force_login(self.editor)
        response = self.add(lot_date='2026-11-20', boxes='1')   # 12-01 LOT이 12-03에 이미 나갔다
        self.assertContains(response, '선입선출')
        self.assertContains(response, '더 늦은 LOT 2026-12-01이 이미 출하되어')
        self.assertEqual(CustomerShipListRow.objects.count(), 0)
        self.assertEqual(self.form(response)[0], '5061-0194')   # 품번은 남아서 LOT만 고쳐 넣으면 된다
        self.assertContains(response, 'data-shipped-lot="2026-12-01"')

    def test_later_lot_in_the_same_list_does_not_block_and_the_older_one_goes_above_it(self):
        self.client.force_login(self.editor)
        self.add(lot_date='2026-12-03', boxes='1')
        response = self.add(lot_date='2026-12-02', boxes='2')   # 같은 날 리스트의 12-03보다 이르지만, 나간 것은 12-01뿐
        self.assertEqual(self.order(), [('5061-0194', '12-02'), ('5061-0194', '12-03')])
        self.assertNotContains(response, '선입선출 경고')
        self.assertEqual([(line['serial_start'], line['serial_end'], line['fifo_lot'])
                          for line in response.context['ship']['lines']], [(1, 2, None), (1, 1, None)])

    def test_same_part_rows_stay_together_in_lot_order_and_new_parts_go_to_the_bottom(self):
        self.more_items()
        self.client.force_login(self.editor)
        self.add(part_no='P2', lot_date='2026-12-02')
        self.add(lot_date='2026-12-03')
        self.add(part_no='P3', lot_date='2026-12-01')
        self.add(lot_date='2026-12-01')                         # 같은 품번의 더 이른 LOT → 그 품번 줄들의 맨 위
        self.add(lot_date='2026-12-02', boxes='1')
        self.add(lot_date='2026-12-02', boxes='2')              # 같은 LOT을 한 번 더 → 먼저 넣은 줄 바로 아래
        response = self.add(part_no='P2', lot_date='2026-12-03')
        self.assertEqual(self.order(), [('P2', '12-02'), ('P2', '12-03'), ('5061-0194', '12-01'), ('5061-0194', '12-02'),
                                        ('5061-0194', '12-02'), ('5061-0194', '12-03'), ('P3', '12-01')])
        lines = response.context['ship']['lines']
        self.assertEqual([(line['row'].quantity, line['serial_start'], line['serial_end']) for line in lines[3:5]],
                         [(15000, 1, 1), (30000, 2, 3)])        # 같은 LOT 두 줄은 넣은 순서대로 시리얼이 이어진다
        self.assertEqual(sorted(CustomerShipListRow.objects.values_list('position', flat=True)), list(range(1, 8)))

    def test_row_taken_out_and_added_again_returns_to_its_place(self):
        self.more_items()
        self.client.force_login(self.editor)
        self.add(part_no='P2', lot_date='2026-12-02')
        self.add(lot_date='2026-12-02')
        self.add(lot_date='2026-12-03')
        self.add(part_no='P3', lot_date='2026-12-01')
        self.remove('5061-0194', '2026-12-02')                  # 같은 품번이 남아 있다 → 다시 넣으면 그 옆 LOT 순
        self.add(lot_date='2026-12-04')
        self.assertEqual(self.order(), [('P2', '12-02'), ('5061-0194', '12-03'), ('5061-0194', '12-04'), ('P3', '12-01')])
        self.remove('P2', '2026-12-02')                         # 그 품번의 하나뿐인 줄(맨 위) → 다시 넣으면 맨 위
        self.add(part_no='P2', lot_date='2026-12-03')
        self.assertEqual(self.order()[0], ('P2', '12-03'))
        self.remove('5061-0194', '2026-12-03')
        self.remove('5061-0194', '2026-12-04')                  # 마지막 줄까지 뺐다 → 있던 자리(P2 아래)를 기억
        self.add(part_no='P4', lot_date='2026-12-01')           # 다른 품번은 맨 아래
        self.add(lot_date='2026-12-02')
        self.assertEqual(self.order(), [('P2', '12-03'), ('5061-0194', '12-02'), ('P3', '12-01'), ('P4', '12-01')])
        self.remove('P3', '2026-12-01')                         # 기억한 윗줄(5061)까지 사라지면 맨 아래로
        self.remove('5061-0194', '2026-12-02')
        self.add(part_no='P3', lot_date='2026-12-01')
        self.assertEqual(self.order(), [('P2', '12-03'), ('P4', '12-01'), ('P3', '12-01')])

    def test_viewer_can_read_the_list_but_cannot_add_or_remove(self):
        row = CustomerShipListRow.objects.create(ship_date=date(2026, 12, 4), part_no='5061-0194',
                                                 lot_date=date(2026, 12, 1), quantity=15000)
        self.client.force_login(self.viewer)
        response = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-04'})
        self.assertContains(response, '20261201')
        self.assertNotContains(response, 'id="csListForm"')
        self.add()
        self.client.post(reverse('material:customer_shipping_list_delete', args=[row.pk]))
        self.assertEqual(list(CustomerShipListRow.objects.values_list('pk', flat=True)), [row.pk])
        self.client.force_login(self.editor)
        self.client.post(reverse('material:customer_shipping_list_delete', args=[row.pk]))
        self.assertEqual(CustomerShipListRow.objects.count(), 0)


class UploadCheckTests(TestCase):
    """송장을 올리면 먼저 출하리스트와 대조한다: 같으면 바로 넣고, 다르면 넣지 않고 확인 대기로 두고 물어본다."""
    DAY = date(2026, 12, 4)
    SAME = [line('RKC08-12202', 105000, '20261029', 'AG1', '000001', '20261204'),
            line('RKC08-12202', 45000, '20261030', 'AG1', '000002', '20261204')]
    WRONG = [line('RKC08-12202', 105000, '20261029', 'AG1', '000001', '20261204'),
             line('RKC08-12202', 40000, '20261030', 'AG1', '000002', '20261204'),     # 리스트는 45,000
             line('ZZ-9', 300, '20261201', 'AG1', '000003', '20261204')]              # 리스트에 없는 품번

    def setUp(self):
        self.url = reverse('material:customer_shipping')
        self.editor = User.objects.create(username='editor')
        self.editor.profile.can_wms_customer_ship_edit = True
        self.editor.profile.save()
        self.viewer = User.objects.create(username='viewer')
        self.viewer.profile.can_wms_customer_ship_view = True
        self.viewer.profile.save()
        CustomerShipItem.objects.create(customer_part_no='RKC08-12202', part_no='RKC08-12202', part_name='TPA',
                                        box_qty=2500, sort_order=10)
        before = CustomerShipUpload.objects.create(file_name='앞선자료.xlsx')       # 12-03까지는 이미 올라와 있다
        CustomerShipRecord.objects.create(upload=before, row_key='k0', part_no='RKC08-12202', quantity=27500,
                                          lot_no='20261029', lot_date=date(2026, 10, 29), invoice_no='AG0',
                                          delivery_seq='000001', invoice_date=date(2026, 12, 3))
        self.first = self.plan(105000, date(2026, 10, 29))
        self.second = self.plan(45000, date(2026, 10, 30))
        self.client.force_login(self.editor)

    def plan(self, qty, lot, part='RKC08-12202'):
        return CustomerShipListRow.objects.create(ship_date=self.DAY, part_no=part, lot_date=lot, quantity=qty)

    def upload(self, lines, name='송장.xlsx', tab='list', **extra):
        data = book(lines, **extra).getvalue()
        return self.client.post(reverse('material:customer_shipping_upload'),
                                {'file': SimpleUploadedFile(name, data), 'tab': tab, 'date': '2026-12-04'},
                                follow=True)

    def answer(self, name, tab='list'):
        pending = CustomerShipPendingUpload.objects.get()
        return self.client.post(reverse(f'material:customer_shipping_pending_{name}', args=[pending.pk]),
                                {'tab': tab, 'date': '2026-12-04'}, follow=True)

    def stored(self):
        """(새로 들어간 납품 내역 줄, 새 올린 기록, 확인 대기 파일) 수. setUp에서 넣어 둔 앞선 자료는 뺀다."""
        return (CustomerShipRecord.objects.exclude(invoice_no='AG0').count(),
                CustomerShipUpload.objects.exclude(file_name='앞선자료.xlsx').count(),
                CustomerShipPendingUpload.objects.count())

    def test_invoice_that_matches_the_list_is_stored_at_once(self):
        response = self.upload(self.SAME)
        self.assertContains(response, '새로 넣은 줄 2건')
        self.assertContains(response, '송장과 일치')
        self.assertNotContains(response, 'id="csPendingCard"')
        self.assertEqual(self.stored(), (2, 1, 0))

    def test_invoice_that_differs_is_held_and_nothing_is_stored(self):
        self.plan(2500, date(2026, 11, 2))                                  # 송장에 없는 줄
        response = self.upload(self.WRONG, tab='info')                      # 다른 탭에서 올려도 그 날짜 리스트로 온다
        self.assertEqual(self.stored(), (0, 0, 1))
        self.assertContains(response, '아직 납품 내역에 넣지 않았습니다')
        self.assertEqual((response.context['tab'], response.context['ship_date']), ('list', self.DAY))
        pending = response.context['pending']
        self.assertEqual((pending['new_count'], pending['gap_count']), (3, 3))
        self.assertEqual([(g['part_no'], g['lot_date'], g['listed'], g['invoiced'], g['state']) for g in pending['gaps']],
                         [('RKC08-12202', date(2026, 10, 30), 45000, 40000, 'differ'),
                          ('RKC08-12202', date(2026, 11, 2), 2500, None, 'missing'),
                          ('ZZ-9', date(2026, 12, 1), None, 300, 'extra')])
        self.assertContains(response, '확인 대기</span>')                     # 송장 대조 칸
        self.assertEqual(response.context['ship']['has_invoice'], False)     # 계산에는 아직 쓰이지 않는다
        for tab in ('info', 'status', 'items', 'uploads'):                   # 카드는 어느 탭에서나 보인다
            self.assertContains(self.client.get(self.url, {'tab': tab}), 'id="csPendingCard"')

    def test_held_file_goes_in_when_the_user_says_so(self):
        self.upload(self.WRONG, name='틀린송장.xlsx')
        response = self.answer('confirm')
        self.assertContains(response, '새로 넣은 줄 3건')
        self.assertEqual(self.stored(), (3, 1, 0))
        upload = CustomerShipUpload.objects.get(file_name='틀린송장.xlsx')
        self.assertEqual((upload.file_name, upload.total_rows, upload.new_rows, upload.duplicate_rows,
                          upload.uploaded_by, upload.first_invoice_date, upload.last_invoice_date),
                         ('틀린송장.xlsx', 3, 3, 0, self.editor, self.DAY, self.DAY))
        record = CustomerShipRecord.objects.get(part_no='ZZ-9')
        self.assertEqual((record.quantity, record.lot_date, record.invoice_date, record.delivery_seq),
                         (300, date(2026, 12, 1), self.DAY, '000003'))
        self.assertEqual(response.context['ship_date'], self.DAY)            # 보던 날짜의 리스트로 돌아온다
        self.assertEqual([l['invoice']['state'] for l in response.context['ship']['lines']], ['same', 'differ'])
        self.assertContains(self.answer_gone('confirm'), '확인 대기 중인 파일이 없습니다')

    def answer_gone(self, name):
        return self.client.post(reverse(f'material:customer_shipping_pending_{name}', args=[999]), follow=True)

    def test_held_file_is_dropped_when_discarded_and_the_fixed_file_goes_in(self):
        self.upload(self.WRONG)
        response = self.answer('discard')
        self.assertContains(response, '버렸습니다')
        self.assertEqual(self.stored(), (0, 0, 0))
        self.assertContains(self.upload(self.SAME), '송장과 일치')            # 전산을 고친 뒤 다시 받은 파일
        self.assertEqual(self.stored(), (2, 1, 0))

    def test_another_file_is_refused_while_one_is_waiting(self):
        self.upload(self.WRONG, name='틀린송장.xlsx')
        response = self.upload(self.SAME, name='고친송장.xlsx')
        self.assertContains(response, '확인 대기 중인 파일이 있습니다')
        self.assertEqual(self.stored(), (0, 0, 1))
        self.assertEqual(CustomerShipPendingUpload.objects.get().file_name, '틀린송장.xlsx')
        self.assertNotContains(response, 'id="csUploadFile"')                # 올리기 창도 파일 칸 대신 안내를 보여 준다

    def test_fixing_the_list_clears_the_differences(self):
        self.upload(self.WRONG[:2])
        self.assertEqual(self.client.get(self.url).context['pending']['gap_count'], 1)
        self.second.quantity = 40000                                         # 실제로 40,000만 나갔다 → 리스트를 고친다
        self.second.save()
        response = self.client.get(self.url, {'tab': 'list', 'date': '2026-12-04'})
        self.assertEqual(response.context['pending']['gap_count'], 0)
        self.assertContains(response, '지금은 출하리스트와 일치합니다')
        self.assertContains(self.answer('confirm'), '송장과 일치')
        self.assertEqual(self.stored(), (2, 1, 0))

    def test_dates_without_a_list_are_stored_without_asking(self):
        response = self.upload([line('RKC08-12202', 5000, '20261030', 'AG9', '000001', '20261205'),
                                line('ZZ-9', 300, '20261201', 'AG9', '000002', '20261207')] + self.SAME)
        self.assertContains(response, '새로 넣은 줄 4건')
        self.assertEqual(self.stored(), (4, 1, 0))

    def test_lines_already_stored_count_together_with_the_new_ones(self):
        self.upload(self.SAME[:1])                                           # 한 줄만 든 파일 → 둘째 줄이 송장에 없다
        self.assertEqual(self.stored(), (0, 0, 1))
        self.answer('confirm')
        response = self.upload(self.SAME)                                    # 나머지가 든 파일: 이미 있는 줄 + 새 줄 = 리스트
        self.assertContains(response, '새로 넣은 줄 1건, 이미 있어서 뺀 줄 1건')
        self.assertEqual(self.stored(), (2, 2, 0))
        self.assertContains(self.upload(self.SAME), '새로 넣은 줄 0건')       # 같은 파일을 또 올려도 묻지 않는다
        self.assertEqual(self.stored(), (2, 3, 0))

    def test_master_items_wait_with_the_held_file(self):
        info = [[None, '양산 일정', '품번', '부품품번', '품명', '박스포장 수량'],
                [None, '신규', 'CKC1D-K0021', 'CKC1D-K0021', 'DUST CAP', 400]]
        self.upload(self.WRONG, sheet_name='출하수량', extra_sheets={'출하정보 (최종 LOT)': info})
        self.assertEqual(CustomerShipItem.objects.count(), 1)
        response = self.answer('confirm', tab='items')
        self.assertContains(response, '품목 기준정보 1개 추가')
        self.assertEqual(response.context['tab'], 'items')
        self.assertEqual(CustomerShipItem.objects.get(part_no='CKC1D-K0021').box_qty, 400)

    def test_viewer_sees_the_waiting_file_but_cannot_answer(self):
        self.upload(self.WRONG)
        self.client.force_login(self.viewer)
        response = self.client.get(self.url)
        self.assertContains(response, 'id="csPendingCard"')
        self.assertNotContains(response, 'customer-shipping/pending/')
        self.answer('confirm')
        self.answer('discard')
        self.assertEqual(self.stored(), (0, 0, 1))


class PasteTests(TestCase):
    """파일 대신 엑셀에서 복사한 칸을 붙여넣어 올린다. 읽은 뒤의 처리(중복 제외·출하리스트 대조)는 파일과 같다."""
    LINES = [line('RKC08-12202', 105000, '20261029', 'AG26121076', '000001', '20261204'),
             line('RKC08-12202', 45000, '20261030', 'AG26121076', '000002', '20261204')]

    def setUp(self):
        self.upload_url = reverse('material:customer_shipping_upload')
        self.editor = User.objects.create(username='editor')
        self.editor.profile.can_wms_customer_ship_edit = True
        self.editor.profile.save()
        self.client.force_login(self.editor)

    def paste(self, text, **extra):
        return self.client.post(self.upload_url, dict({'pasted': text, 'tab': 'uploads'}, **extra), follow=True)

    def stored(self):
        return (CustomerShipRecord.objects.count(), CustomerShipUpload.objects.count(),
                CustomerShipPendingUpload.objects.count())

    def test_pasted_cells_are_stored_like_a_file(self):
        head = [name.replace('DeliverySeq', 'Delivery\nSeq') for name in HEAD]       # 머리글 칸 안의 줄바꿈
        lines = [list(values) for values in self.LINES]
        lines[0][3] = '경신\n_050WP_8F'                                              # 품명 칸 안의 줄바꿈
        response = self.paste(clip([head] + lines + [[None] * 25], lead_column=True))
        self.assertContains(response, '붙여넣은 2줄 중 새로 넣은 줄 2건')
        self.assertEqual(
            list(CustomerShipRecord.objects.values_list('part_no', 'quantity', 'lot_date', 'invoice_date', 'invoice_no',
                                                        'delivery_seq', 'order_line', 'box_qty')),
            [('RKC08-12202', 105000, date(2026, 10, 29), date(2026, 12, 4), 'AG26121076', '000001', '00010', 2500),
             ('RKC08-12202', 45000, date(2026, 10, 30), date(2026, 12, 4), 'AG26121076', '000002', '00010', 2500)])
        upload = CustomerShipUpload.objects.get()
        self.assertEqual((upload.file_name, upload.uploaded_by, upload.total_rows, upload.new_rows),
                         ('붙여넣기', self.editor, 2, 2))
        # 같은 자료를 파일로 올리면 이미 있는 줄로 본다: 붙여넣기와 파일이 같은 줄로 읽힌다
        same_file = SimpleUploadedFile('같은자료.xlsx', book(self.LINES).getvalue())
        response = self.client.post(self.upload_url, {'file': same_file}, follow=True)
        self.assertContains(response, '새로 넣은 줄 0건, 이미 있어서 뺀 줄 2건')

    def test_paste_without_the_header_line_is_refused(self):
        self.assertContains(self.paste(clip(self.LINES)), '머리글 줄')
        self.assertContains(self.paste('아무 글자나 붙여넣음'), '머리글 줄')
        self.assertEqual(self.stored(), (0, 0, 0))

    def test_cells_shown_as_hashes_are_refused(self):
        lines = [list(self.LINES[0])]
        lines[0][10] = '#######'                                                    # 칸이 좁아 값 대신 ####가 복사됐다
        self.assertContains(self.paste(clip([HEAD] + lines)), '####로 보이는 칸')
        self.assertEqual(self.stored(), (0, 0, 0))

    def test_file_and_paste_together_or_neither_is_refused(self):
        self.assertContains(self.paste('  \r\n'), '올릴 파일을 고르거나')
        response = self.paste(clip([HEAD] + self.LINES), file=SimpleUploadedFile('a.xlsx', book(self.LINES).getvalue()))
        self.assertContains(response, '하나만 써 주세요')
        self.assertEqual(self.stored(), (0, 0, 0))

    def test_unreadable_pasted_lines_are_reported_by_their_position(self):
        broken = line('RKC08-12202', 100, '20261029', 'AG26121076', '000003', '날짜아님')
        response = self.paste(clip([HEAD] + self.LINES + [broken]))
        self.assertContains(response, '붙여넣은 내용의 줄 번호: 4')
        self.assertEqual(self.stored(), (2, 1, 0))

    def test_pasted_invoice_that_differs_from_the_list_is_held_like_a_file(self):
        CustomerShipListRow.objects.create(ship_date=date(2026, 12, 4), part_no='RKC08-12202',
                                           lot_date=date(2026, 10, 29), quantity=100000)
        response = self.paste(clip([HEAD] + self.LINES))
        self.assertContains(response, '붙여넣은 내용이 출하리스트와 2곳 다릅니다')
        self.assertEqual(self.stored(), (0, 0, 1))
        pending = CustomerShipPendingUpload.objects.get()
        self.assertEqual(pending.file_name, '붙여넣기')
        self.client.post(reverse('material:customer_shipping_pending_confirm', args=[pending.pk]))
        self.assertEqual(self.stored(), (2, 1, 0))
        self.assertEqual(CustomerShipUpload.objects.get().file_name, '붙여넣기')
