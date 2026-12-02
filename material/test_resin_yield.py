"""성형 원단위 중량 관리: 파지 비고 해석, 재료 행별 중량 계산, BOM 보완, 화면·엑셀."""
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

import openpyxl
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.utils import timezone

from orders.models import Part
from .models import BOMItem, MaterialTransaction, MoldingMaster, Product, ResinType, Warehouse
from .resin_yield import build_report, parse_scrap, resin_yield, resin_yield_excel


def erp_rows(*rows):
    return True, {'resultData': [dict(zip(('equipNm', 'itemCd', 'goodQt', 'badQt', 'remarkDc'), r),
                                      wrDt='20261005', itemNm='', wrCd='WR1') for r in rows]}, None


class ParseScrapTests(TestCase):
    def test_five_digits_with_leading_zeros_and_m7_four_digits(self):
        self.assertEqual(parse_scrap('01475', 'M311'), (1475, None))
        self.assertEqual(parse_scrap('00125', 'M204'), (125, None))
        self.assertEqual(parse_scrap('6100', 'M702'), (6100, None))
        self.assertEqual(parse_scrap('A670 01036', 'M105'), (1036, None))

    def test_empty_is_zero_and_other_text_is_flagged(self):
        self.assertEqual(parse_scrap(None, 'M105'), (0, None))
        self.assertEqual(parse_scrap('A', 'M105'), (0, '숫자 형식 아님'))
        self.assertEqual(parse_scrap('6500', 'M311')[0], 6500)
        self.assertIn('4자리', parse_scrap('6500', 'M311')[1])


class ReportTests(TestCase):
    def setUp(self):
        cache.clear()
        # 재료 2행(재료1 + M/B): 파지는 총소요량 비율 9:1로 나뉜다
        MoldingMaster.objects.create(part_no='P-1', part_name='CASE', material_type='재료1', material_part_no='ZR1',
                                     material_name='PC TEST', cavity=2, product_weight=10, runner_weight=4,
                                     total_material=9)
        MoldingMaster.objects.create(part_no='P-1', part_name='CASE', material_type='M/B', material_part_no='ZR9',
                                     material_name='MB BLACK', cavity=2, product_weight=1, runner_weight=0,
                                     total_material=1)
        ResinType.objects.create(material_part_no='ZR1', resin_type='PC')
        part = Part.objects.create(part_no='P-1', part_name='CASE')
        molding = Warehouse.objects.create(code='3000', name='3공장 창고')
        assembly = Warehouse.objects.create(code='4300', name='제조현장')
        bad = Warehouse.objects.create(code='8000', name='불량창고')
        common = dict(part=part, warehouse_from=molding, warehouse_to=bad,
                      date=timezone.make_aware(datetime(2026, 10, 10)))
        MaterialTransaction.objects.create(transaction_no='MV1', transaction_type='TRF_ERP', quantity=20, **common)
        MaterialTransaction.objects.create(transaction_no='ADJ', transaction_type='ADJ_ERP_IN', quantity=999, **common)
        # 조립 현장에서 나온 불량은 성형 원단위에 넣지 않는다
        MaterialTransaction.objects.create(transaction_no='MV3', transaction_type='TRF_ERP', quantity=300,
                                           **{**common, 'warehouse_from': assembly})
        MaterialTransaction.objects.create(transaction_no='MV2', transaction_type='TRF_ERP', quantity=5,
                                           **{**common, 'part': Part.objects.create(part_no='ASSY-1')})
        # 이 달 생산이 없는 성형품의 검사불량 (이전 생산분)
        MoldingMaster.objects.create(part_no='OLD-1', part_name='COVER', material_type='재료1', material_part_no='ZR1',
                                     material_name='PC TEST', cavity=1, product_weight=50, runner_weight=5,
                                     total_material=55)
        MaterialTransaction.objects.create(transaction_no='MV4', transaction_type='TRF_ERP', quantity=4,
                                           **{**common, 'part': Part.objects.create(part_no='OLD-1')})

    def report(self):
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows(
                ('M311', 'P-1', 1000, 10, '02000'), ('M311', 'P-1', 500, 0, None),
                ('M311', 'X-9', 100, 0, '00500'), ('A01', 'P-1', 9999, 0, '99999'))):
            return build_report(2026, 10)

    def test_weights_per_material_line(self):
        rep = self.report()
        main, mb = rep['lines']
        self.assertEqual((main['material_type'], main['resin'], mb['resin']), ('재료1', 'PC', 'M/B'))
        self.assertEqual(main['produced'], 1510)  # 성형 설비(M*) 실적만
        self.assertAlmostEqual(main['good_kg'], (1500 - 20) * 10 / 1000)  # 검사불량은 양품에서 빼서 스크랩으로
        self.assertAlmostEqual(main['bad_kg'], 0.1)
        self.assertAlmostEqual(main['inspect_kg'], 0.2)  # 3000 출발만, 재고 맞춤 기록 제외
        self.assertAlmostEqual(main['runner_kg'], 1510 * 4 / 2 / 1000)
        self.assertAlmostEqual(main['scrap_kg'], 1.8)
        self.assertAlmostEqual(mb['scrap_kg'], 0.2)
        self.assertAlmostEqual(main['unit_standard'], 12)
        self.assertAlmostEqual(main['total_kg'], 15 + 0.1 + 3.02 + 1.8)  # 총 사용량 = 실제 투입량

    def test_usage_variance_splits_excess_into_defects_and_purge(self):
        main, mb = self.report()['lines']
        unit = 10 + 4 / 2  # 기준 원단위 = 제품중량 + 런너 ÷ C/V
        self.assertEqual(main['good_net_qty'], 1480)  # 양품 1,500 − 검사불량 20
        self.assertAlmostEqual(main['std_usage_kg'], 1480 * unit / 1000)
        self.assertAlmostEqual(main['over_bad_kg'], 10 * unit / 1000)
        self.assertAlmostEqual(main['over_inspect_kg'], 20 * unit / 1000)
        self.assertAlmostEqual(main['over_scrap_kg'], 1.8)
        # 실제 − 기준 = 불량품에 들어간 수지(런너 몫 포함) + 파지
        self.assertAlmostEqual(main['over_kg'], main['over_bad_kg'] + main['over_inspect_kg'] + main['over_scrap_kg'])
        self.assertEqual(main['main_cause'], '파지')

    def test_summaries_count_production_once_and_list_unregistered_parts(self):
        rep = self.report()
        self.assertEqual(rep['totals']['produced'], 1510)
        self.assertEqual([u['part_no'] for u in rep['unregistered']], ['X-9'])
        self.assertEqual(rep['unregistered_scrap_kg'], 0.5)
        self.assertEqual({g['key'] for g in rep['by_resin']}, {'PC', 'M/B'})

    def test_groups_list_the_products_that_used_each_material(self):
        rep = self.report()
        zr1 = next(g for g in rep['by_material'] if g['key'] == 'ZR1')
        self.assertEqual([r['part_no'] for r in zr1['lines']], ['P-1'])
        self.assertAlmostEqual(sum(r['total_kg'] for r in zr1['lines']), zr1['total_kg'])
        self.assertIn('p-1', zr1['search'])
        pc = next(g for g in rep['by_resin'] if g['key'] == 'PC')
        self.assertEqual([(m['key'], [r['part_no'] for r in m['lines']]) for m in pc['materials']], [('ZR1', ['P-1'])])
        self.assertAlmostEqual(sum(m['total_kg'] for m in pc['materials']), pc['total_kg'])

    def test_page_has_search_on_every_table_and_expandable_usage(self):
        request = RequestFactory().get('/', {'month': '2026-10'})
        request.user = User.objects.create(username='ry-search', is_superuser=True)
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows(('M311', 'P-1', 10, 0, '00100'))):
            html = resin_yield(request).content.decode()
        self.assertEqual(html.count('class="ry-q"'), 4)  # 품번별·생산량 대비·재질별·원재료별
        self.assertEqual(html.count('<table class="ry-sub">'), 4)  # 원재료 2개 + 재질 2개(재질마다 원재료 1개)
        self.assertEqual(html.count('class="ry-mat"'), 2)

    def test_prior_production_defects_are_kept_out_of_the_table(self):
        rep = self.report()
        self.assertNotIn('OLD-1', {r['part_no'] for r in rep['lines']})
        self.assertEqual([(d['part_no'], d['defect_qty']) for d in rep['prior_defects']], [('OLD-1', 4)])
        self.assertAlmostEqual(rep['prior_defect_kg'], 0.2)

    def test_page_and_excel(self):
        request = RequestFactory().get('/', {'month': '2026-10'})
        request.user = User.objects.create(username='ry', is_superuser=True)
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows(('M311', 'P-1', 10, 0, '00100'))):
            self.assertEqual(resin_yield(request).status_code, 200)
            response = resin_yield_excel(request)
        wb = openpyxl.load_workbook(BytesIO(response.content))
        self.assertEqual(wb.sheetnames, ['원단위 중량 관리기준', '재질별 집계', '생산량 대비 원재료 사용량', '원재료별 사용량', '확인 필요'])
        ws = wb['원단위 중량 관리기준']
        self.assertEqual((ws['A1'].value, ws['B4'].value), ('생산품목별 원단위 중량 관리기준 자료 (2026년 10월)', 'P-1'))
        self.assertIn('[ 수지별 소계 ]', [ws.cell(r, 1).value for r in range(1, ws.max_row + 1)])
        self.assertEqual((wb['재질별 집계']['B5'].value, wb['재질별 집계']['E4'].value), ('M/B', '①양품중량'))

    def test_month_without_production_still_renders(self):
        # 2026-11-02 운영 500: 실적 0건인 달은 합계 칸이 비어 숫자 필터가 '' 를 받았다
        request = RequestFactory().get('/', {'month': '2026-11'})
        request.user = User.objects.create(username='ry-empty', is_superuser=True)
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows()):
            self.assertEqual(resin_yield(request).status_code, 200)
            self.assertEqual(resin_yield_excel(request).status_code, 200)

    def test_erp_failure_is_reported(self):
        with patch('material.resin_yield.call_erp_api', return_value=(False, None, 'timeout')):
            self.assertEqual(build_report(2026, 9), {'error': 'timeout'})


class BomFallbackTests(TestCase):
    def setUp(self):
        cache.clear()
        # -D는 기본 코드와 다른 재료다 (ZR253 PA66 / ZR253-D POM): 접미어까지 정확히 일치할 때만 재질 표 사용
        ResinType.objects.create(material_part_no='ZR276', resin_type='PA66')
        ResinType.objects.create(material_part_no='ZR276-D', resin_type='PC+ABS')
        for part_no in ('B-1', 'B-2'):
            product = Product.objects.create(part_no=part_no, part_name='DECO COVER')
            BOMItem.objects.create(product=product, child_part_no='ZR276-D', child_part_name='PC+ABS HP-1000XL',
                                   required_qty='0.348')
            BOMItem.objects.create(product=product, child_part_no='SCREW-1', child_part_name='SCREW', required_qty=2)

    def report(self):
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows(
                ('M702', 'B-1', 100, 2, '6100'), ('M311', 'B-2', 100, 2, '01000'))):
            return build_report(2026, 10)

    def test_m7_part_from_bom_is_runnerless_single_cavity(self):
        row = next(r for r in self.report()['lines'] if r['part_no'] == 'B-1')
        self.assertEqual((row['source'], row['material_part_no'], row['resin']), ('BOM', 'ZR276-D', 'PC+ABS'))
        self.assertEqual((row['runner_included'], row['cavity'], row['product_weight'], row['runner_weight']),
                         (False, 1, 348.0, 0.0))
        self.assertAlmostEqual(row['good_kg'], 34.8)
        self.assertAlmostEqual(row['bad_kg'], 0.696)
        self.assertAlmostEqual(row['scrap_kg'], 6.1)

    def test_other_machines_bom_quantity_includes_runner(self):
        rep = self.report()
        row = next(r for r in rep['lines'] if r['part_no'] == 'B-2')
        self.assertTrue(row['runner_included'])
        self.assertEqual(row['runner_kg'], 0)
        self.assertEqual((rep['bom_parts'], rep['unregistered']), (['B-2'], []))


class OrderCheckTests(TestCase):
    """재고·발주 탭: 끝난 달 3개 평균 사용량과 3200·3000·2000 창고 재고를 견준다."""

    def setUp(self):
        cache.clear()
        for no, material in (('P-1', 'ZR1'), ('P-2', 'ZR2'), ('P-3', 'ZR3')):
            MoldingMaster.objects.create(part_no=no, part_name=no, material_type='재료1', material_part_no=material,
                                         material_name=f'PC {material}', cavity=1, product_weight=1000,
                                         runner_weight=0, total_material=1000)
        self.warehouses = {code: Warehouse.objects.create(code=code, name=f'창고{code}')
                           for code in ('3200', '3000', '2000', '4300')}
        self.stock('ZR1', '3200', 40)
        self.stock('ZR1', '3000', 20)
        self.stock('ZR1', '4300', 500)  # 대상 창고가 아니라 세지 않는다
        self.stock('ZR2', '2000', 500)
        # ZR3은 SCM 품목 마스터에 없다 → 재고 없음

    def stock(self, part_no, warehouse, quantity):
        from .models import MaterialStock
        part, _ = Part.objects.get_or_create(part_no=part_no, defaults={'part_name': part_no})
        MaterialStock.objects.create(part=part, warehouse=self.warehouses[warehouse], quantity=quantity)

    def order(self, year=2026, month=11):
        from datetime import date
        from .resin_order import build_order_report

        def erp(path, params):  # 제품 1개 = 원재료 1kg. 8월 60 / 9월 90 / 10월 150 / 11월(진행 중) 30
            made = {'202608': 60, '202609': 90, '202610': 150, '202611': 30}.get(params['wrDtFrom'][:6], 0)
            return erp_rows(('M311', 'P-1', made, 0, None), ('M311', 'P-2', made, 0, None),
                            ('M311', 'P-3', made, 0, None))
        with patch('material.resin_yield.call_erp_api', side_effect=erp):
            return build_order_report(year, month, today=date(2026, 11, 25))

    def test_average_skips_the_month_in_progress(self):
        from datetime import date
        from .resin_order import average_months
        self.assertEqual(average_months(2026, 11, date(2026, 11, 25)), [(2026, 8), (2026, 9), (2026, 10)])
        self.assertEqual(average_months(2026, 10, date(2026, 11, 25)), [(2026, 8), (2026, 9), (2026, 10)])
        self.assertEqual(average_months(2026, 2, date(2026, 11, 25)), [(2025, 12), (2026, 1), (2026, 2)])

    def test_flags_materials_with_less_stock_than_a_month_of_use(self):
        order = self.order()
        rows = {r['material_part_no']: r for r in order['rows']}
        self.assertEqual([r['material_part_no'] for r in order['rows']], ['ZR3', 'ZR1', 'ZR2'])
        self.assertEqual((rows['ZR1']['month_kg'], rows['ZR1']['average_kg'], rows['ZR1']['monthly']),
                         (30, 100, [60, 90, 150]))
        self.assertEqual((rows['ZR1']['by_warehouse'], rows['ZR1']['stock_kg']), ([40, 20, 0], 60))
        self.assertEqual((rows['ZR1']['status'], rows['ZR1']['short_kg'], rows['ZR1']['cover_months']),
                         ('부족', 40, 0.6))
        self.assertEqual((rows['ZR2']['status'], rows['ZR2']['need']), ('충분', False))
        self.assertEqual((rows['ZR3']['status'], rows['ZR3']['short_kg'], rows['ZR3']['registered']),
                         ('재고 없음', 100, False))
        self.assertEqual((order['empty_count'], order['short_count'], order['need_count']), (1, 1, 2))

    def test_lowercase_material_code_in_the_master_still_finds_the_part_and_its_stock(self):
        # 2026-12-02 운영: 성형 마스터에 'zr734'처럼 소문자로 들어간 17종이 '미등록 / 재고 없음'으로 나왔다
        MoldingMaster.objects.filter(material_part_no='ZR1').update(material_part_no='zr1')
        rows = {r['material_part_no']: r for r in self.order()['rows']}
        self.assertNotIn('zr1', rows)
        self.assertEqual((rows['ZR1']['registered'], rows['ZR1']['stock_kg'], rows['ZR1']['status']), (True, 60, '부족'))

    def test_tab_and_excel(self):
        from .resin_order import resin_order, resin_order_excel
        request = RequestFactory().get('/', {'month': '2026-10'})
        request.user = User.objects.create(username='ry-order', is_superuser=True)
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows(('M311', 'P-1', 100, 0, None))):
            html = resin_order(request).content.decode()
            response = resin_order_excel(request)
            page = resin_yield(request).content.decode()
        self.assertIn('id="ryOrderBox"', page)
        self.assertEqual(html.count('data-need="1"'), 1)
        self.assertIn('3200', html)
        wb = openpyxl.load_workbook(BytesIO(response.content))
        self.assertEqual(wb.sheetnames, ['발주 필요', '전체 원재료'])
        ws = wb['발주 필요']
        self.assertEqual([ws.cell(4, c).value for c in (1, 2, 3)], ['●', '부족', 'ZR1'])
        self.assertEqual(ws.max_row, 4)


class MaterialCodeCaseTests(TestCase):
    """성형 마스터 저장: 재료품번은 대문자로 들어간다 (품목 마스터·재고와 짝을 맞추려고)."""

    def test_save_screen_uppercases_the_material_code(self):
        from django.urls import reverse
        self.client.force_login(User.objects.create(username='mm-case', is_superuser=True))
        self.client.post(reverse('material:molding_master_save'), {
            'part_no': 'P-CASE', 'material_type': '재료1', 'material_part_no': ' zr734 ', 'material_name': 'tribit'})
        self.assertEqual(MoldingMaster.objects.get(part_no='P-CASE').material_part_no, 'ZR734')

    def test_resin_table_matches_regardless_of_case(self):
        cache.clear()
        MoldingMaster.objects.create(part_no='P-9', part_name='X', material_type='재료1', material_part_no='zr9',
                                     material_name='UNKNOWN NAME', cavity=1, product_weight=10, total_material=10)
        ResinType.objects.create(material_part_no='ZR9', resin_type='PBT')
        with patch('material.resin_yield.call_erp_api', return_value=erp_rows(('M311', 'P-9', 10, 0, None))):
            line = build_report(2026, 10)['lines'][0]
        self.assertEqual((line['material_part_no'], line['resin']), ('ZR9', 'PBT'))
