"""ERP 발주 받아 두기와 「원재료 발주」 화면의 발주 잔량·최근 입고."""
from datetime import date, datetime
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase
from django.urls import resolve, reverse
from django.utils import timezone

from orders.models import Part
from . import erp_purchase_orders
from .models import ErpPurchaseOrder, ErpPurchaseOrderLine, MaterialStock, MaterialTransaction, Warehouse

TODAY = date(2026, 12, 16)


def header(po_no, day='20261210', modified='A'):
    return {'poNb': po_no, 'poDt': day, 'trCd': '01425', 'modifyDt': modified}


def line(seq, part_no, quantity, received=0, due='20270106', **extra):
    return dict({'poSq': seq, 'itemCd': part_no, 'poQt': quantity, 'rcvQt': received, 'dueDt': due, 'expireYn': '1',
                 'poUm': 4321.5, 'pogAm': 99999}, **extra)


class FakeErp:
    """발주 목록·상세 조회를 흉내 낸다. 부른 발주번호를 적어 둔다."""

    def __init__(self, headers, details, fail=()):
        self.headers, self.details, self.fail, self.asked = headers, details, set(fail), []

    def __call__(self, api, body):
        if api == erp_purchase_orders.HEADER_API:
            if self.headers is None:
                return False, None, 'ERP 응답 없음'
            return True, {'resultData': self.headers}, None
        self.asked.append(body['poNb'])
        if body['poNb'] in self.fail:
            return False, None, '시간 초과'
        return True, {'resultData': self.details.get(body['poNb'], [])}, None


def run(erp):
    with patch.object(erp_purchase_orders, '_call', erp):
        return erp_purchase_orders.sync(today=TODAY)


class SyncTests(TestCase):
    def setUp(self):
        self.erp = FakeErp(
            [header('PO1'), header('PO2'), header('PO3')],
            {'PO1': [line(1, 'ZR179', 6000), line(2, '30123-AB000', 500)],        # 원재료가 아닌 줄은 버린다
             'PO2': [line(1, 'zr901', 1000, 1000)],                               # 다 들어왔다
             'PO3': [line(1, '99999-00000', 10)]})                                # 원재료가 없는 발주서

    def test_stores_only_raw_material_lines_without_prices(self):
        result = run(self.erp)
        self.assertEqual((result['ok'], result['headers'], result['asked'], result['lines']), (True, 3, 3, 2))
        self.assertEqual(ErpPurchaseOrder.objects.count(), 3)                     # 발주서는 모두 기억한다
        rows = {l.part_no: l for l in ErpPurchaseOrderLine.objects.select_related('order')}
        self.assertEqual(sorted(rows), ['ZR179', 'ZR901'])                        # 소문자 품번은 대문자로
        self.assertEqual((rows['ZR179'].quantity, rows['ZR179'].received, rows['ZR179'].open, rows['ZR179'].due_date),
                         (6000, 0, True, date(2027, 1, 6)))
        self.assertFalse(rows['ZR901'].open)
        self.assertEqual(rows['ZR179'].order.po_date, date(2026, 12, 10))
        names = [f.name for f in ErpPurchaseOrderLine._meta.fields]
        self.assertFalse([n for n in names if 'price' in n or 'amount' in n or n in ('poUm', 'pogAm')])   # 단가·금액은 저장하지 않는다

    def test_asks_again_only_for_open_or_changed_orders(self):
        run(self.erp)
        self.erp.asked.clear()
        self.erp.details['PO1'] = [line(1, 'ZR179', 6000, 2500)]                  # 일부 입고
        result = run(self.erp)
        self.assertEqual(self.erp.asked, ['PO1'])                                 # 다 들어온 PO2, 원재료 없는 PO3은 다시 묻지 않는다
        self.assertEqual(result['asked'], 1)
        self.assertEqual(ErpPurchaseOrderLine.objects.get(part_no='ZR179').received, 2500)
        self.erp.asked.clear()
        self.erp.headers[2] = header('PO3', modified='B')                         # ERP에서 고친 발주서
        self.erp.details['PO3'] = [line(1, 'ZR700', 2000)]
        run(self.erp)
        self.assertEqual(sorted(self.erp.asked), ['PO1', 'PO3'])
        self.assertTrue(ErpPurchaseOrderLine.objects.filter(part_no='ZR700', open=True).exists())

    def test_failed_calls_change_nothing(self):
        run(self.erp)
        self.erp.fail = {'PO1'}
        self.erp.details['PO1'] = []
        result = run(self.erp)
        self.assertEqual(result['failed'], 1)
        self.assertTrue(ErpPurchaseOrderLine.objects.filter(part_no='ZR179', open=True).exists())   # 실패한 발주서는 그대로
        self.erp.headers = None                                                   # 목록 조회 실패
        result = run(self.erp)
        self.assertFalse(result['ok'])
        self.assertEqual(ErpPurchaseOrder.objects.count(), 3)

    def test_orders_deleted_in_erp_are_removed_but_an_empty_list_is_not_trusted(self):
        run(self.erp)
        self.erp.headers = []                                                     # 목록이 통째로 비어 오면 지우지 않는다
        run(self.erp)
        self.assertEqual(ErpPurchaseOrder.objects.count(), 3)
        self.erp.headers = [header('PO2'), header('PO3')]                         # PO1을 ERP에서 지웠다
        result = run(self.erp)
        self.assertEqual(result['removed'], 1)
        self.assertFalse(ErpPurchaseOrderLine.objects.filter(part_no='ZR179').exists())

    def test_cancelled_line_and_fully_received_line_are_not_open(self):
        self.erp.details['PO1'] = [line(1, 'ZR179', 6000, expireYn='0'), line(2, 'ZR616', 1000, 1000.0)]
        run(self.erp)
        self.assertFalse(ErpPurchaseOrderLine.objects.filter(open=True).exists())
        self.assertEqual(erp_purchase_orders.open_orders(['ZR179', 'ZR616'], TODAY), {})


class OrderPageTests(TestCase):
    """평균 한 달 100kg을 쓰는 원재료 셋: 재고 60(부족 40), 재고 0(부족 100), 재고 500(충분)."""

    def setUp(self):
        self.warehouse = Warehouse.objects.create(code='3000', name='3공장 창고')
        for code, stock in (('ZR1', 60), ('ZR2', 0), ('ZR3', 500)):
            part = Part.objects.create(part_no=code, part_name=code)
            if stock:
                MaterialStock.objects.create(part=part, warehouse=self.warehouse, quantity=stock)
            for month in (9, 10, 11):
                self.move(part, 'ISU_ERP', -100, datetime(2026, month, 15, 10, 0))

    def move(self, part, kind, quantity, at):
        MaterialTransaction.objects.create(transaction_no=f'{kind}-{MaterialTransaction.objects.count()}', transaction_type=kind,
                                           part=part, quantity=quantity, warehouse_to=self.warehouse, date=timezone.make_aware(at))

    def po(self, po_no, part_no, quantity, received=0, due=date(2027, 1, 6), day=date(2026, 12, 10)):
        order, _ = ErpPurchaseOrder.objects.get_or_create(po_no=po_no, defaults={'po_date': day, 'listed_at': timezone.now()})
        ErpPurchaseOrderLine.objects.create(order=order, seq=order.lines.count() + 1, part_no=part_no, quantity=quantity,
                                            received=received, due_date=due, open=quantity > received)

    def rows(self):
        from .resin_order import build_order_report
        report = build_order_report(2026, 12, today=TODAY)
        return report, {r['material_part_no']: r for r in report['rows']}

    def test_open_order_that_covers_the_shortage_is_not_flagged(self):
        self.po('PO1', 'ZR1', 1000, 950)                 # 잔량 50 ≥ 부족 40 → 발주됨
        self.po('PO2', 'ZR2', 60)                        # 잔량 60 < 부족 100 → 여전히 발주 필요
        self.po('PO3', 'ZR2', 30, due=date(2026, 12, 20))
        self.po('PO4', 'ZR3', 2000)                      # 충분한 원재료의 발주도 잔량은 보여 준다
        report, rows = self.rows()
        self.assertEqual((rows['ZR1']['status'], rows['ZR1']['po_open_kg'], rows['ZR1']['ordered'], rows['ZR1']['need']),
                         ('부족', 50, True, False))
        self.assertEqual((rows['ZR2']['po_open_kg'], rows['ZR2']['ordered'], rows['ZR2']['need']), (90, False, True))
        self.assertEqual(rows['ZR2']['po_due'], date(2026, 12, 20))             # 가장 빠른 납기
        self.assertEqual([l['po_no'] for l in rows['ZR2']['po_lines']], ['PO3', 'PO2'])
        self.assertEqual((rows['ZR3']['po_open_kg'], rows['ZR3']['ordered'], rows['ZR3']['need']), (2000, False, False))
        self.assertEqual((report['empty_count'], report['short_count'], report['need_count'], report['ordered_count']), (1, 1, 1, 1))

    def test_without_orders_nothing_changes(self):
        report, rows = self.rows()
        self.assertEqual((rows['ZR1']['need'], rows['ZR1']['ordered'], rows['ZR1']['po_open_kg'], rows['ZR1']['po_lines']), (True, False, 0, []))
        self.assertEqual(report['need_count'], 2)
        self.assertIsNone(report['po_synced_at'])

    def test_old_orders_never_received_are_ignored(self):
        self.po('PO-OLD', 'ZR1', 1000, day=date(2025, 6, 1))
        self.assertEqual(self.rows()[1]['ZR1']['po_open_kg'], 0)

    def test_order_past_its_due_date_is_marked_late(self):
        from .resin_order import build_workbook, resin_order
        self.po('PO-LATE', 'ZR3', 225, due=date(2026, 12, 7))        # 납기 12-07, 오늘 12-16, 아직 안 들어옴
        self.po('PO-LATE', 'ZR3', 1000, due=date(2027, 1, 6))
        self.po('PO-TODAY', 'ZR1', 100, due=TODAY)                   # 납기가 오늘이면 아직 지난 것이 아니다
        self.po('PO-NODUE', 'ZR2', 100, due=None)
        report, rows = self.rows()
        self.assertEqual((rows['ZR3']['po_late'], rows['ZR3']['po_late_kg'], rows['ZR3']['po_due']), (True, 225, date(2026, 12, 7)))
        self.assertEqual([l['late'] for l in rows['ZR3']['po_lines']], [True, False])
        self.assertIn('납기 2026-12-07 지남', rows['ZR3']['po_text'])
        self.assertEqual((rows['ZR1']['po_late'], rows['ZR2']['po_late'], report['late_count']), (False, False, 1))
        sheet = build_workbook(report, 2026, 12)['전체 원재료']
        heads = [c.value for c in sheet[3]]
        row = next(r for r in sheet.iter_rows(min_row=4, values_only=True) if r[2] == 'ZR3')
        self.assertEqual(row[heads.index('입고 예정일')], '2026-12-07 지남')

    def test_last_receipt_is_the_latest_day_with_its_total(self):
        part = Part.objects.get(part_no='ZR1')
        self.move(part, 'IN_ERP', 1000, datetime(2026, 11, 3, 9, 0))
        self.move(part, 'IN_MANUAL', 300, datetime(2026, 12, 9, 9, 0))
        self.move(part, 'IN_SCM', 200, datetime(2026, 12, 9, 14, 0))
        self.move(part, 'TRANSFER', 999, datetime(2026, 12, 12, 9, 0))           # 창고 이동은 입고가 아니다
        _, rows = self.rows()
        self.assertEqual((rows['ZR1']['receipt_date'], rows['ZR1']['receipt_kg']), (date(2026, 12, 9), 500))
        self.assertEqual((rows['ZR2']['receipt_date'], rows['ZR2']['receipt_kg']), (None, None))

    def test_page_and_excel_show_orders(self):
        from .resin_order import build_workbook, resin_order
        self.po('PO2612000067', 'ZR1', 1000, 950)
        request = RequestFactory().get('/', {'month': '2026-12'})
        request.user = User.objects.create(username='planner', is_superuser=True)
        request.resolver_match = resolve(reverse('material:resin_order'))
        html = resin_order(request).content.decode()
        self.assertIn('발주 잔량', html)
        self.assertIn('PO2612000067', html)              # 행에 마우스를 올리면 보이는 발주 내역
        self.assertIn('발주 완료', html)
        self.assertIn('data-states="short ordered po"', html)   # 상태 단추가 거르는 기준
        self.assertIn('id="roVendor"', html)
        self.assertIn('data-state="late"', html)
        self.assertNotIn('ERP 발주를 아직 받지 않았습니다', html)
        report, _ = self.rows()
        sheet = build_workbook(report, 2026, 12)['전체 원재료']
        heads = [c.value for c in sheet[3]]
        row = next(r for r in sheet.iter_rows(min_row=4, values_only=True) if r[2] == 'ZR1')
        self.assertEqual((row[heads.index('발주 잔량(kg)')], row[heads.index('입고 예정일')]), (50, '2027-01-06'))
        self.assertIn('PO2612000067', row[heads.index('발주 내역')])
        self.assertEqual(row[1], '부족 · 발주됨')
        self.assertNotIn('ZR1', [r[2] for r in build_workbook(report, 2026, 12)['발주 필요'].iter_rows(min_row=4, values_only=True)])

    def test_materials_shipped_to_other_companies_are_listed_apart_and_never_judged(self):
        other = Warehouse.objects.create(code='4200', name='4공장 자재창고')
        scm_only = Warehouse.objects.create(code='8100', name='수입검사 대기')
        part = Part.objects.create(part_no='ZR9', part_name='사급 재료')
        MaterialStock.objects.create(part=part, warehouse=other, quantity=40)
        MaterialStock.objects.create(part=part, warehouse=scm_only, quantity=999)      # SCM 전용 창고는 세지 않는다
        for month, kg in ((7, 600), (9, 300), (12, 50)):
            self.move(part, 'OUT_ERP', -kg, datetime(2026, month, 5, 10, 0))
        self.move(Part.objects.get(part_no='ZR1'), 'OUT_ERP', -30, datetime(2026, 11, 5, 10, 0))
        report, rows = self.rows()
        self.assertEqual([r['material_part_no'] for r in report['rows']], ['ZR2', 'ZR1', 'ZR3'])        # 사내 품목과 판정은 그대로
        self.assertEqual((rows['ZR1']['month_kg'], rows['ZR1']['average_kg'], rows['ZR1']['ships'], rows['ZR3']['ships']), (0, 100, True, False))
        supply = {r['material_part_no']: r for r in report['supply_rows']}
        self.assertEqual([r['material_part_no'] for r in report['supply_rows']], ['ZR9', 'ZR1'])        # 자주 나간 것부터
        nine = supply['ZR9']
        self.assertEqual((nine['month_kg'], nine['average_kg'], nine['out_months'], nine['stock_kg'], nine['shared']), (50, 150, 2, 40, False))
        self.assertEqual([(p['code'], p['kg']) for p in nine['stock_places']], [('4200', 40)])
        self.assertEqual((nine['status'], nine['need'], nine['section'], nine['states']), ('충분', False, 'supply', 'supply'))
        self.assertEqual((supply['ZR1']['shared'], supply['ZR1']['out_months'], supply['ZR1']['stock_kg']), (True, 1, 60))
        self.assertEqual(len(report['screen_rows']), 5)

    def test_states_tell_which_filter_buttons_a_row_belongs_to(self):
        self.po('PO1', 'ZR1', 1000, 950)                 # 부족 40, 잔량 50 → 발주됨
        self.po('PO2', 'ZR2', 30, due=date(2026, 12, 1))  # 재고 없음, 잔량 30 < 부족 100, 납기 지남
        report, rows = self.rows()
        self.assertEqual(rows['ZR1']['states'], 'short ordered po')
        self.assertEqual(rows['ZR2']['states'], 'need empty po late')
        self.assertEqual(rows['ZR3']['states'], '')
        # 화면 묶음과 결론: 발주해야 할 것(납기 지난 발주가 있어도 모자람) → 발주 나가 있는 것 → 충분한 것
        self.assertEqual([(r['material_part_no'], r['section'], r['verdict']) for r in report['rows']],
                         [('ZR2', 'todo', 'late_short'), ('ZR1', 'wait', 'filled'), ('ZR3', 'ok', 'fine')])
        self.assertEqual(rows['ZR2']['gap_kg'], 70)        # 발주 30이 다 들어와도 70 모자람
        self.assertEqual((rows['ZR1']['po_qty_kg'], rows['ZR1']['po_received_kg'], rows['ZR1']['po_open_kg']), (1000, 950, 50))   # 발주 대비 입고
        self.assertEqual((report['po_count'], report['po_kg'], report['short_kg']), (2, 80, 140))

    def test_excel_filter_follows_the_conditions_chosen_on_screen(self):
        from .resin_order import filter_rows
        self.po('PO2612000067', 'ZR1', 1000, 950)
        report, _ = self.rows()
        rows = report['rows']
        codes = lambda params: [r['material_part_no'] for r in filter_rows(rows, params)[0]]
        self.assertEqual(codes({}), [r['material_part_no'] for r in rows])     # 조건이 없으면 그대로
        self.assertEqual(codes({'state': 'need'}), ['ZR2'])
        self.assertEqual(codes({'state': 'ordered'}), ['ZR1'])
        self.assertEqual(codes({'q': 'po2612000067'}), ['ZR1'])                # 발주번호로도 찾는다
        self.assertEqual(codes({'q': 'zr 3'}), ['ZR3'])                        # 낱말을 모두 가진 것만
        self.assertEqual(codes({'vendor': '업체 없음'}), codes({}))               # 주거래처가 없는 품목
        self.assertEqual(codes({'vendor': '없는 업체'}), [])
        self.assertEqual(codes({'vendor': '없는 업체|업체 없음'}), codes({}))       # 여러 개를 고르면 그중 하나에만 맞아도 된다
        self.assertEqual(filter_rows(rows, {'resin': 'PP|ABS'})[1], '재질 PP, ABS')
        self.assertEqual(codes({'sort': 'stock-'}), ['ZR3', 'ZR1', 'ZR2'])
        self.assertEqual(codes({'sort': 'stock'}), ['ZR2', 'ZR1', 'ZR3'])
        self.assertEqual(codes({'state': '엉뚱한 값', 'sort': '엉뚱한 값'}), codes({}))
        self.assertEqual(filter_rows(rows, {'q': 'ZR', 'state': 'need'})[1], '검색 zr · 발주 필요')
