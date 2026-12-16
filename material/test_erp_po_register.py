"""원재료 발주 화면의 ERP 발주 등록. ERP는 가짜로 바꿔 부른다."""
import json
from datetime import date, datetime
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from orders.models import Part, Vendor
from . import erp_po_register
from .models import ErpPurchaseOrder, ErpPurchaseOrderLine, ErpPurchaseOrderRequest, MaterialTransaction, Warehouse

TODAY = date(2026, 12, 16)


class FakeErp:
    """직전 발주 두 건(원화 PO1: ZR1 단가 2,500 / 엔화 PO2: ZR2)을 돌려주고, 등록 요청을 모아 둔다."""

    def __init__(self, answer=(True, {'resultCode': 0, 'resultData': 'PO2612000999'}, None)):
        self.sent, self.answer = [], answer
        self.headers = {
            'PO1': {'poNb': 'PO1', 'trCd': '00123', 'vatFg': '0', 'exchCd': 'KRW', 'poFg': '0', 'lcYn': '0', 'umvatFg': '0'},
            'PO2': {'poNb': 'PO2', 'trCd': '00900', 'vatFg': '1', 'exchCd': 'JPY', 'poFg': '4', 'lcYn': '0', 'umvatFg': '0'},
            'PO3': {'poNb': 'PO3', 'trCd': '00123', 'vatFg': '0', 'exchCd': 'KRW', 'poFg': '0', 'lcYn': '0', 'umvatFg': '0'},
        }
        self.details = {
            'PO1': [{'itemCd': 'ZR1', 'poSq': 1, 'poQt': 500, 'poUm': 2500, 'umFg': '1', 'dueDt': '20261210'}],
            'PO2': [{'itemCd': 'ZR2', 'poSq': 1, 'poQt': 300, 'poUm': 0, 'dueDt': '20261210'}],
            'PO3': [{'itemCd': 'ZR3', 'poSq': 1, 'poQt': 100, 'poUm': 0, 'dueDt': '20261210'}],
        }

    def __call__(self, api, body):
        if api == erp_po_register.HEADER_API:
            return True, {'resultData': list(self.headers.values())}, None
        if api == erp_po_register.DETAIL_API:
            return True, {'resultData': self.details[body['poNb']]}, None
        if api == erp_po_register.RECEIPT_HEADER_API:
            return True, {'resultData': [{'rcvNb': 'RV1', 'trCd': '00555', 'vatFg': '0', 'exchCd': 'KRW', 'poFg': '0', 'umvatFg': '0'},
                                         {'rcvNb': 'RV2', 'trCd': '00900', 'vatFg': '1', 'exchCd': 'USD', 'poFg': '4', 'umvatFg': '0'}]}, None
        if api == erp_po_register.RECEIPT_DETAIL_API:
            return True, {'resultData': [{'itemCd': 'ZR9', 'rcvSq': 1, 'rcvQt': 10, 'rcvUm': 1},
                                         {'itemCd': 'ZR1' if body['rcvNb'] == 'RV1' else 'ZR3', 'rcvSq': 2, 'rcvQt': 1000, 'rcvUm': 2700, 'umFg': '1'}]}, None
        self.sent.append(body)
        if self.answer[0]:                               # 등록된 발주는 다음부터 ERP 조회에도 나온다
            po_no = self.answer[1]['resultData']
            self.headers[po_no] = {**{k: body[k] for k in ('trCd', 'vatFg', 'exchCd', 'poFg', 'lcYn', 'umvatFg')}, 'poNb': po_no}
            self.details[po_no] = body['detail']
        return self.answer


class RegisterTests(TestCase):
    def setUp(self):
        vendor = Vendor.objects.create(name='대휘폴리머', code='V1', erp_code='00123')
        for code in ('ZR1', 'ZR2', 'ZR3', 'ZR4'):
            Part.objects.create(part_no=code, part_name=f'{code} 재료', vendor=vendor)
        for po_no, code in (('PO1', 'ZR1'), ('PO2', 'ZR2'), ('PO3', 'ZR3')):
            order = ErpPurchaseOrder.objects.create(po_no=po_no, po_date=date(2026, 12, 3), listed_at=timezone.now())
            ErpPurchaseOrderLine.objects.create(order=order, seq=1, part_no=code, quantity=500, due_date=date(2026, 12, 10))
        self.admin = User.objects.create(username='admin', is_superuser=True, is_staff=True)

    def test_draft_copies_vendor_and_price_from_the_last_order_and_packs_the_quantity(self):
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            plan = erp_po_register.draft(['ZR1', 'ZR2', 'ZR3', 'ZR4'], {'ZR1': 132.4}, TODAY)
        self.assertEqual([(v['code'], v['name'], v['vat_name']) for v in plan['vendors']], [('00123', '대휘폴리머', '매입과세')])
        line = plan['vendors'][0]['lines'][0]
        self.assertEqual([(l['part_no'], l['price']) for l in plan['vendors'][0]['lines']], [('ZR1', 2500), ('ZR3', 0)])   # 직전 발주에 단가가 없으면 0
        self.assertEqual((line['part_no'], line['quantity'], line['price'], line['due']), ('ZR1', 150, 2500, '2026-12-23'))   # 132.4 → 25kg 단위 올림, 납기 간격 7일
        reasons = {s['part_no']: s['reason'] for s in plan['skipped']}
        self.assertIn('수입', reasons['ZR2'])
        self.assertNotIn('ZR3', reasons)
        self.assertEqual([(u['part_no'], u['suggest']) for u in plan['unassigned']], [('ZR4', '00123')])     # 최근 발주가 없으면 거래처를 골라야 한다
        self.assertIn({'code': '00123', 'name': '대휘폴리머'}, plan['vendor_options'])
        self.assertEqual(erp.sent, [])                    # 초안은 ERP에 아무것도 쓰지 않는다

    def receive(self, part_no, number, day):
        warehouse, _ = Warehouse.objects.get_or_create(code='3200', defaults={'name': '원재료창고'})
        MaterialTransaction.objects.create(transaction_no=f'T-{number}', transaction_type='IN_ERP', part=Part.objects.get(part_no=part_no), quantity=1000,
                                           warehouse_to=warehouse, erp_incoming_no=number, date=timezone.make_aware(datetime(2026, 12, day, 9, 0)))

    def test_the_last_receipt_comes_before_the_last_order(self):
        Vendor.objects.create(name='입고거래처', code='V5', erp_code='00555')
        self.receive('ZR1', 'RV1-2', 14)                  # 원화 입고, 단가 2,700
        self.receive('ZR3', 'RV2-2', 14)                  # 달러 입고
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            plan = erp_po_register.draft(['ZR1', 'ZR3'], {}, TODAY)
            results = erp_po_register.submit(self.admin, 'rv', {'ZR1': {'quantity': 100, 'due': '2026-12-30'}}, TODAY)
        line = plan['vendors'][0]['lines'][0]
        self.assertEqual((plan['vendors'][0]['name'], line['basis'], line['price'], line['last_date'], line['last_quantity'], line['due']),
                         ('입고거래처', '입고', 2700, '2026-12-14', 1000, '2026-12-23'))     # 거래처·단가는 입고에서, 납기 간격은 직전 발주에서
        self.assertIn('수입', plan['skipped'][0]['reason'])
        self.assertEqual((results[0]['status'], erp.sent[0]['trCd'], erp.sent[0]['detail'][0]['poUm']), ('done', '00555', 2700))

    def test_pack_rounds_up_to_the_bag_size(self):
        self.assertEqual([erp_po_register.pack(q) for q in (0, 0.2, 25, 25.1, 432)], [25, 25, 25, 50, 450])

    def test_submit_registers_one_order_per_vendor_with_the_erp_price(self):
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            results = erp_po_register.submit(self.admin, 'tok1', {'ZR1': {'quantity': 200, 'due': '2026-12-30'}}, TODAY)
        self.assertEqual([(r['status'], r['po_no']) for r in results], [('done', 'PO2612000999')])
        body = erp.sent[0]
        self.assertEqual((body['trCd'], body['keyFg'], body['keyDt'], body['vatFg'], body['exchCd']), ('00123', 'PO', '20261216', '0', 'KRW'))
        self.assertEqual(body['detail'], [{'poSq': 1, 'itemCd': 'ZR1', 'dueDt': '20261230', 'shipreqDt': '20261230', 'poQt': 200, 'poUm': 2500,
                                           'exchCd': 'KRW', 'pogAm': 500000, 'pogvAm1': 50000, 'poghAm1': 550000, 'qcFg': '0', 'umFg': '1'}])
        log = ErpPurchaseOrderRequest.objects.get()
        self.assertEqual((log.status, log.po_no, log.user, log.lines), ('done', 'PO2612000999', self.admin, [{'part_no': 'ZR1', 'quantity': 200, 'due': '2026-12-30'}]))
        self.assertNotIn('2500', json.dumps(log.lines))   # 단가는 남기지 않는다
        line = ErpPurchaseOrderLine.objects.get(order__po_no='PO2612000999')      # 화면에 바로 보이게 넣어 둔다
        self.assertEqual((line.part_no, line.quantity, line.open, line.due_date), ('ZR1', 200, True, date(2026, 12, 30)))

    def test_an_item_without_a_price_is_registered_with_zero(self):
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            results = erp_po_register.submit(self.admin, 'tok0', {'ZR3': {'quantity': 100, 'due': '2026-12-30'}}, TODAY)
        self.assertEqual(results[0]['status'], 'done')
        row = erp.sent[0]['detail'][0]
        self.assertEqual((row['itemCd'], row['poQt'], row['poUm'], row['pogAm'], row['pogvAm1'], row['poghAm1']), ('ZR3', 100, 0, 0, 0, 0))

    def test_an_item_never_ordered_goes_to_the_vendor_a_person_chose(self):
        Vendor.objects.create(name='새거래처', code='V2', erp_code='00777')
        Vendor.objects.create(name='일본상사', code='V3', erp_code='00900')
        ErpPurchaseOrder.objects.filter(po_no='PO2').update(vendor_code='00900')      # 일본상사의 최근 발주는 엔화
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            nothing = erp_po_register.submit(self.admin, 'a', {'ZR4': {'quantity': 50, 'due': '2026-12-30', 'vendor': ''}}, TODAY)
            foreign = erp_po_register.submit(self.admin, 'b', {'ZR4': {'quantity': 50, 'due': '2026-12-30', 'vendor': '00900'}}, TODAY)
            unknown = erp_po_register.submit(self.admin, 'c', {'ZR4': {'quantity': 50, 'due': '2026-12-30', 'vendor': '99999'}}, TODAY)
            self.assertEqual(erp.sent, [])
            done = erp_po_register.submit(self.admin, 'd', {'ZR4': {'quantity': 50, 'due': '2026-12-30', 'vendor': '00777'}}, TODAY)
        self.assertIn('거래처를 고르지 않았습니다', nothing[0]['message'])
        self.assertIn('수입', foreign[0]['message'])
        self.assertIn('찾지 못했습니다', unknown[0]['message'])
        self.assertEqual((done[0]['status'], done[0]['vendor']), ('done', '새거래처'))
        body = erp.sent[0]
        self.assertEqual((body['trCd'], body['vatFg'], body['exchCd'], body['poFg'], body['lcYn']), ('00777', '0', 'KRW', '0', '0'))   # 국내 발주 기본값
        self.assertEqual((body['detail'][0]['itemCd'], body['detail'][0]['poQt'], body['detail'][0]['poUm']), ('ZR4', 50, 0))

    def test_the_same_request_is_not_sent_twice(self):
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            erp_po_register.submit(self.admin, 'tok1', {'ZR1': {'quantity': 200, 'due': '2026-12-30'}}, TODAY)
            again = erp_po_register.submit(self.admin, 'tok1', {'ZR1': {'quantity': 200, 'due': '2026-12-30'}}, TODAY)
        self.assertEqual(again[0]['status'], 'duplicate')
        self.assertEqual(len(erp.sent), 1)

    def test_no_answer_is_kept_as_needing_a_check_and_a_refusal_as_failed(self):
        for answer, status in (((False, None, 'ERP API 타임아웃 (30초 초과)'), 'unknown'), ((False, {'resultCode': -1}, '거래처 오류'), 'failed')):
            erp = FakeErp(answer)
            with patch.object(erp_po_register, '_call', erp):
                results = erp_po_register.submit(self.admin, f'tok-{status}', {'ZR1': {'quantity': 200, 'due': '2026-12-30'}}, TODAY)
            self.assertEqual(results[0]['status'], status)
            self.assertEqual(ErpPurchaseOrderRequest.objects.get(token=f'tok-{status}:00123').status, status)
        self.assertFalse(ErpPurchaseOrderLine.objects.filter(order__po_no='').exists())
        self.assertEqual(ErpPurchaseOrder.objects.count(), 3)

    def test_only_an_administrator_can_register_and_bad_input_is_refused(self):
        url = reverse('material:resin_order_po_submit')
        send = lambda lines: self.client.post(url, json.dumps({'token': 't', 'lines': lines}), content_type='application/json')
        erp = FakeErp()
        with patch.object(erp_po_register, '_call', erp):
            staff = User.objects.create(username='staff', is_staff=True)
            self.client.force_login(staff)
            self.assertIn(send([{'part_no': 'ZR1', 'quantity': 200, 'due': '2099-01-01'}]).status_code, (302, 403))
            self.client.force_login(self.admin)
            self.assertEqual(self.client.get(url).status_code, 405)
            for bad in ({'part_no': 'ZR1', 'quantity': 0, 'due': '2099-01-01'}, {'part_no': 'ZR1', 'quantity': 10.5, 'due': '2099-01-01'},
                        {'part_no': 'ZR1', 'quantity': 100, 'due': '2020-01-01'}, {'part_no': 'ZR1', 'quantity': 100, 'due': ''}):
                self.assertEqual(send([bad]).status_code, 400)
            self.assertEqual(erp.sent, [])
            response = send([{'part_no': 'ZR1', 'quantity': 200, 'due': '2099-01-01', 'price': 1}])     # 화면이 보낸 단가는 쓰지 않는다
            self.assertEqual(response.json()['results'][0]['status'], 'done')
            self.assertEqual(erp.sent[0]['detail'][0]['poUm'], 2500)

    def test_page_shows_the_register_button_only_to_an_administrator(self):
        url = reverse('material:resin_order')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(url), 'id="roOrderBtn"')
        viewer = User.objects.create(username='viewer', is_staff=True)
        self.client.force_login(viewer)
        response = self.client.get(url)
        if response.status_code == 200:
            self.assertNotContains(response, 'id="roOrderBtn"')
