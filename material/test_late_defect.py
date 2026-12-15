"""합격 후 불량 등록 회귀 테스트. 화면(납품서 스캔 → 판정)으로 입고를 만든 뒤 불량을 등록한다.

운영 DB·ERP·외부 HTTP 없이 실행한다.
"""
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

from material.models import MaterialStock, MaterialTransaction, Warehouse
from orders.models import DeliveryOrder, Incoming, ReturnLog, UserProfile
from orders.remaining import order_progress
from orders.returns import acknowledge_return, ship_return
from orders.test_scm_remodel import RemodelBase, messages_of
from qms.models import ImportInspection

D = Decimal


class LateDefectBase(RemodelBase):
    def setUp(self):
        super().setUp()
        self.hold = Warehouse.objects.create(code='8100', name='Inspection hold')
        self.store = Warehouse.objects.create(code='4200', name='Material')
        self.line = Warehouse.objects.create(code='4300', name='Line')
        self.bad = Warehouse.objects.create(code='8200', name='Nonconforming')
        self.po = self.order(qty=1000, erp='PO-LD')

    def stock(self, wh):
        row = MaterialStock.objects.filter(warehouse=wh, part=self.part, lot_no=self.today).first()
        return row.quantity if row else D(0)

    def receive(self, qty=1000, inspection=True):
        delivery = self.deliver(qty, order=self.po)
        self.client.force_login(self.admin)
        data = {'order_id': delivery.pk, 'inspection_needed': 'yes' if inspection else 'no'}
        data['target_warehouse_code' if inspection else 'direct_warehouse_code'] = '4200'
        self.client.post(reverse('receive_delivery_order_confirm'), data)
        origin = MaterialTransaction.objects.get(ref_delivery_order=delivery.order_no,
                                                 transaction_type__in=['IN_SCM', 'IN_MANUAL'])
        return delivery, origin

    def judge(self, origin, good, bad=0):
        inspection = ImportInspection.objects.get(inbound_transaction=origin)
        self.client.post(reverse('qms:import_inspection_detail', args=[inspection.pk]),
                         {'decision': 'COMPLETE', 'qty_good': good, 'qty_bad': bad, 'remark': 'test'})
        inspection.refresh_from_db()
        return inspection

    def move(self, src, dst, qty):
        row = MaterialStock.objects.get(warehouse=src, part=self.part, lot_no=self.today)
        MaterialStock.objects.filter(pk=row.pk).update(quantity=row.quantity - qty)
        target, _ = MaterialStock.objects.get_or_create(warehouse=dst, part=self.part, lot_no=self.today)
        MaterialStock.objects.filter(pk=target.pk).update(quantity=target.quantity + qty)
        MaterialTransaction.objects.create(
            transaction_no=f'MV-{uuid.uuid4().hex[:20]}', transaction_type='TRANSFER', part=self.part,
            lot_no=self.today, quantity=qty, warehouse_from=src, warehouse_to=dst)

    def defect(self, origin, wh, qty, reason='치수 불량', user=None, key=None, follow=True):
        self.client.force_login(user or self.admin)
        row = MaterialStock.objects.filter(warehouse=wh, part=self.part, lot_no=self.today).first()
        return self.client.post(reverse('material:late_defect', args=[origin.pk]), {
            'stock_id': row.pk if row else 0, 'quantity': qty, 'reason': reason,
            'request_key': key or str(uuid.uuid4())}, follow=follow)


class InspectedReceiptTests(LateDefectBase):
    def test_defect_in_the_receiving_warehouse(self):
        delivery, origin = self.receive()
        self.judge(origin, 1000)
        response = self.defect(origin, self.store, 5)
        self.assertTrue(any('불량 5개' in m for m in messages_of(response)), messages_of(response))
        self.assertEqual((self.stock(self.store), self.stock(self.bad)), (995, 5))
        inspection = ImportInspection.objects.get(inbound_transaction=origin)
        self.assertEqual((inspection.qty_good, inspection.qty_bad, inspection.status), (995, 5, 'APPROVED'))
        self.assertEqual(inspection.correction_history[-1]['type'], 'late_defect')
        case = ReturnLog.objects.get(source_incoming=origin)
        self.assertEqual((case.quantity, case.delivery_order_id), (5, delivery.pk))
        self.assertEqual(Incoming.objects.get(delivery_order_no=delivery.order_no).confirmed_qty, 995)
        self.assertTrue(MaterialTransaction.objects.filter(pk=origin.pk).exists())   # 입고 기록은 그대로
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'APPROVED')

    def test_defect_found_on_the_line_after_a_move(self):
        """시뮬레이션에서 세 경로가 모두 막혔던 상황: 300개를 현장으로 옮긴 뒤 불량 5개."""
        _, origin = self.receive()
        self.judge(origin, 1000)
        self.move(self.store, self.line, 300)
        self.defect(origin, self.line, 5)
        self.assertEqual((self.stock(self.store), self.stock(self.line), self.stock(self.bad)), (700, 295, 5))
        recall = MaterialTransaction.objects.get(transaction_no__startswith='LDM-')
        self.assertEqual((recall.warehouse_from, recall.warehouse_to, recall.quantity), (self.line, self.store, 5))
        isolate = MaterialTransaction.objects.get(transaction_no__startswith='LDF-')
        self.assertEqual((isolate.warehouse_from, isolate.warehouse_to), (self.store, self.bad))
        self.assertEqual(ReturnLog.objects.get(source_incoming=origin).quantity, 5)
        page = self.client.get(reverse('material:late_defect', args=[origin.pk]))
        self.assertEqual(page.context['history'][0].found_warehouse, self.line)   # 이력에는 발견한 창고가 보인다

    def test_return_flow_continues_to_po_remaining(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        self.defect(origin, self.store, 5)
        case = ReturnLog.objects.get(source_incoming=origin)
        shipment = ship_return(case.pk, 5, self.admin, str(uuid.uuid4()))
        self.assertEqual(self.stock(self.bad), 0)
        self.assertEqual(order_progress([self.po])[self.po.pk].remaining, 0)
        supplier = type(self.supplier).objects.get(pk=self.supplier.pk)   # 프로필 캐시 없이 다시 읽는다
        acknowledge_return(case.pk, shipment.pk, supplier)
        self.assertEqual(order_progress([self.po])[self.po.pk].remaining, 5)

    def test_second_defect_adds_to_the_same_return_case(self):
        _, origin = self.receive()
        self.judge(origin, 990, 10)                     # 검사 때 이미 불량 10
        self.defect(origin, self.store, 5)
        case = ReturnLog.objects.get(source_incoming=origin)
        self.assertEqual(case.quantity, 15)
        inspection = ImportInspection.objects.get(inbound_transaction=origin)
        self.assertEqual((inspection.qty_good, inspection.qty_bad), (985, 15))
        self.assertEqual(self.stock(self.bad), 15)

    def test_limits_and_duplicates(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        self.move(self.store, self.line, 300)
        response = self.defect(origin, self.line, 301)            # 그 창고 재고보다 많음
        self.assertTrue(any('부족' in m for m in messages_of(response)), messages_of(response))
        key = str(uuid.uuid4())
        self.defect(origin, self.store, 5, key=key)
        again = self.defect(origin, self.store, 5, key=key)        # 같은 요청 재전송
        self.assertTrue(any('이미 처리된' in m for m in messages_of(again)))
        self.assertEqual(self.stock(self.bad), 5)
        self.assertEqual(ReturnLog.objects.get(source_incoming=origin).quantity, 5)
        self.defect(origin, self.store, 5, reason='   ')           # 사유 없음
        self.assertEqual(self.stock(self.bad), 5)

    def test_pending_inspection_is_sent_to_the_inspection_screen(self):
        _, origin = self.receive()
        self.client.force_login(self.admin)
        page = self.client.get(reverse('material:late_defect', args=[origin.pk]))
        self.assertContains(page, '아직 검사 판정 전입니다')
        self.defect(origin, self.hold, 5)
        self.assertEqual(self.stock(self.bad), 0)

    def test_cancel_and_correction_stay_blocked_afterwards(self):
        _, origin = self.receive()
        inspection = self.judge(origin, 1000)
        self.defect(origin, self.store, 5)
        self.client.post(reverse('qms:import_inspection_detail', args=[inspection.pk]),
                         {'decision': 'CANCEL', 'correction_reason': '되돌리기 시도'})
        inspection.refresh_from_db()
        self.assertEqual((inspection.status, inspection.qty_good), ('APPROVED', 995))
        self.assertEqual(self.stock(self.bad), 5)


class UninspectedReceiptTests(LateDefectBase):
    def test_direct_receipt_gets_a_defect_record_without_cancelling(self):
        delivery, origin = self.receive(inspection=False)
        self.assertFalse(ImportInspection.objects.exists())
        self.defect(origin, self.store, 7)
        self.assertEqual((self.stock(self.store), self.stock(self.bad)), (993, 7))
        self.assertEqual(ReturnLog.objects.get(source_incoming=origin).quantity, 7)
        self.assertEqual(Incoming.objects.get(delivery_order_no=delivery.order_no).confirmed_qty, 993)
        delivery.refresh_from_db()
        self.assertTrue(delivery.is_received)                      # 납품서는 입고완료로 남는다
        self.defect(origin, self.store, 3)
        self.assertEqual(ReturnLog.objects.get(source_incoming=origin).quantity, 10)
        response = self.defect(origin, self.store, 991)            # 남은 양품 990개 초과
        self.assertTrue(any('남은 양품' in m for m in messages_of(response)), messages_of(response))


class PermissionAndGuardTests(LateDefectBase):
    def test_vendor_and_unprivileged_staff_cannot_register(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        UserProfile.objects.filter(user=self.supplier).update(can_wms_stock_return=True)
        self.defect(origin, self.store, 5, user=self.supplier)
        self.defect(origin, self.store, 5, user=self.staff('no-perm-staff'))
        self.assertEqual(self.stock(self.bad), 0)
        self.defect(origin, self.store, 5, user=self.staff('qc', can_qms_inspection_edit=True))
        self.assertEqual(self.stock(self.bad), 5)

    def test_manual_move_into_nonconforming_warehouse_is_refused(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        row = MaterialStock.objects.get(warehouse=self.store, part=self.part, lot_no=self.today)
        self.client.force_login(self.admin)
        response = self.client.post(reverse('material:stock_move'), {
            'part_no[]': [self.part.part_no], 'stock_id[]': [row.pk], 'from_loc[]': ['4200'], 'to_loc[]': ['8200'],
            'move_qty[]': ['5'], 'label_ids[]': ['[]'], 'fifo_reason[]': [''], 'move_date[]': ['']}, follow=True)
        self.assertTrue(any('불량 등록' in m for m in messages_of(response)), messages_of(response))
        self.assertEqual((self.stock(self.store), self.stock(self.bad)), (1000, 0))


@override_settings(ERP_ENABLED=True)
class ErpQuantityTests(LateDefectBase):
    """ERP에 등록된 입고는 삭제 후 줄어든 수량으로 다시 등록 요청한다 (판정 정정과 같은 방식)."""

    def setUp(self):
        super().setUp()
        self.register = patch('material.erp_api.register_erp_incoming', return_value=(True, 'RV-NEW', None)).start()
        self.delete = patch('material.erp_api.delete_erp_incoming', return_value=(True, None)).start()
        self.erp_move = patch('material.erp_api.register_erp_stock_move', return_value=(True, 'MV-1', None)).start()
        self.addCleanup(patch.stopall)

    def test_receipt_quantity_is_reduced_and_recall_move_is_sent(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        ok_move = MaterialTransaction.objects.get(source_incoming=origin, remark__startswith='[수입검사] 양품')
        MaterialTransaction.objects.filter(pk=ok_move.pk).update(erp_incoming_no='RV-OLD', erp_sync_status='SUCCESS')
        self.register.reset_mock()
        self.move(self.store, self.line, 300)
        self.defect(origin, self.line, 5)
        self.delete.assert_called_once_with('RV-OLD')
        args, kwargs = self.register.call_args
        self.assertEqual((args[0].pk, args[1], args[2]), (ok_move.pk, 995, '4200'))
        self.assertEqual(kwargs['erp_order_no'], 'PO-LD')
        move_args = self.erp_move.call_args[0]
        self.assertEqual((move_args[1], move_args[2], move_args[3]), (5, '4300', '4200'))

    def test_erp_delete_failure_rolls_everything_back(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        ok_move = MaterialTransaction.objects.get(source_incoming=origin, remark__startswith='[수입검사] 양품')
        MaterialTransaction.objects.filter(pk=ok_move.pk).update(erp_incoming_no='RV-OLD', erp_sync_status='SUCCESS')
        self.delete.return_value = (False, 'closed')
        response = self.defect(origin, self.store, 5)
        self.assertTrue(any('ERP 입고 수량을 줄이지 못했습니다' in m for m in messages_of(response)))
        self.assertEqual((self.stock(self.store), self.stock(self.bad)), (1000, 0))
        self.assertFalse(ReturnLog.objects.exists())
        self.assertEqual(ImportInspection.objects.get(inbound_transaction=origin).qty_good, 1000)


@override_settings(ERP_ENABLED=True)
class PriceReregistrationTests(LateDefectBase):
    """단가 재반영: 불량 등록으로 줄어든 수량 유지, 단가 1회 조회, 직접 입력 확인·이력, 입고 건만 대상."""

    def setUp(self):
        super().setUp()
        from orders.models import Vendor
        Vendor.objects.filter(pk=self.vendor.pk).update(erp_code='TR-A')
        self.api = patch('material.erp_api.call_erp_api', side_effect=AssertionError('ERP call inside request')).start()
        self.price = patch('material.erp_api.fetch_erp_item_price', return_value=(100, 110)).start()
        self.addCleanup(patch.stopall)

    def reprice(self, trx, **body):
        import json
        self.client.force_login(self.admin)
        return self.client.post(reverse('material:reregister_erp_price', args=[trx.pk]),
                                json.dumps(body), content_type='application/json').json()

    def jobs(self, trx):
        from material.models import ERPIncomingOperation
        return ERPIncomingOperation.objects.filter(transaction=trx, kind='REGISTER').order_by('created_at')

    def accepted_receipt(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        ok_move = MaterialTransaction.objects.get(source_incoming=origin, remark__startswith='[수입검사] 양품')
        return origin, ok_move

    def test_quantity_reduced_by_a_late_defect_is_kept(self):
        origin, ok_move = self.accepted_receipt()
        self.defect(origin, self.store, 5)
        self.price.reset_mock()
        result = self.reprice(ok_move)
        self.assertTrue(result['success'], result)
        detail = self.jobs(ok_move).last().payload['detail'][0]
        self.assertEqual((detail['rcvQt'], detail['rcvUm'], detail['rcvgAm']), (995, 100, 99500))
        self.assertEqual(self.price.call_count, 1)             # 확인용·등록용으로 두 번 조회하지 않는다

    def test_manual_price_is_logged_and_large_changes_need_confirmation(self):
        from material.models import ERPIncomingEvent
        _, ok_move = self.accepted_receipt()
        self.price.reset_mock()                                  # 검사 판정 때의 최초 등록 조회는 세지 않는다
        first = self.reprice(ok_move, unit_price='120')
        self.assertTrue(first['success'], first)
        self.assertEqual(self.jobs(ok_move).last().payload['detail'][0]['rcvUm'], 120)
        event = ERPIncomingEvent.objects.filter(action='PRICE').latest('pk')
        self.assertEqual(event.actor, self.admin)
        self.assertIn('120', event.message)

        typo = self.reprice(ok_move, unit_price='12000')        # 0을 두 개 더 붙임
        self.assertFalse(typo['success'])
        self.assertTrue(typo['need_confirm'])
        self.assertEqual(self.jobs(ok_move).last().payload['detail'][0]['rcvUm'], 120)   # 바뀌지 않음
        confirmed = self.reprice(ok_move, unit_price='12000', confirmed=True)
        self.assertTrue(confirmed['success'], confirmed)
        self.assertEqual(self.jobs(ok_move).last().payload['detail'][0]['rcvUm'], 12000)
        self.price.assert_not_called()                           # 직접 입력은 ERP 단가를 조회하지 않는다

    def test_invalid_prices_are_refused(self):
        _, ok_move = self.accepted_receipt()
        for bad in ('abc', '0', '-5', '1.23456'):
            with self.subTest(price=bad):
                self.assertFalse(self.reprice(ok_move, unit_price=bad)['success'])

    def test_only_receipts_can_be_repriced(self):
        _, origin = self.receive()
        self.judge(origin, 1000)
        self.move(self.store, self.line, 300)
        plain_move = MaterialTransaction.objects.get(transaction_no__startswith='MV-')
        result = self.reprice(plain_move, unit_price='120')
        self.assertFalse(result['success'])
        self.assertIn('입고 건만', result['error'])
        self.assertFalse(self.jobs(plain_move).exists())

    def test_erp_delete_refusal_keeps_the_existing_request(self):
        _, ok_move = self.accepted_receipt()
        self.reprice(ok_move, unit_price='120')
        pending = self.jobs(ok_move).last()
        MaterialTransaction.objects.filter(pk=ok_move.pk).update(erp_incoming_no='RV-OLD')
        type(pending).objects.filter(pk=pending.pk).update(status='FAILED')
        with patch('material.erp_api.delete_erp_incoming', return_value=(False, 'closed')):
            result = self.reprice(ok_move, unit_price='130')
        self.assertFalse(result['success'])
        pending.refresh_from_db()
        self.assertEqual(pending.status, 'FAILED')              # 취소로 바뀐 채 남지 않는다
        ok_move.refresh_from_db()
        self.assertEqual(ok_move.erp_incoming_no, 'RV-OLD')


class DefectTabTests(LateDefectBase):
    """[불량 반품 처리] 화면의 [불량 등록] 탭: 품번·LOT로 입고 건을 찾아 불량 등록으로 들어간다."""

    def page(self, **params):
        return self.client.get(reverse('material:stock_return'), params).content.decode()

    def test_search_lists_the_receipt_with_what_is_left_and_where(self):
        delivery, origin = self.receive(1000)
        self.judge(origin, good=990, bad=10)
        self.move(self.store, self.line, 300)
        html = self.page(tab='defect', dq=self.part.part_no)
        self.assertIn(reverse('material:late_defect', args=[origin.pk]), html)
        self.assertIn(delivery.order_no, html)
        self.assertIn('(4200) Material · 690개', html)
        self.assertIn('(4300) Line · 300개', html)
        self.assertNotIn('선택 항목 반출 확정', html)                    # 반출 처리 탭의 내용은 나오지 않는다
        by_lot = self.page(tab='defect', dq=f'{self.today:%Y-%m-%d}')
        self.assertIn(reverse('material:late_defect', args=[origin.pk]), by_lot)

    def test_receipts_that_cannot_be_registered_say_why(self):
        _, origin = self.receive(1000)                                    # 아직 판정 전
        html = self.page(tab='defect', dq=self.part.part_no)
        self.assertIn('아직 검사 판정 전입니다', html)
        self.assertNotIn(reverse('material:late_defect', args=[origin.pk]), html)
        self.judge(origin, good=1000)
        MaterialStock.objects.filter(part=self.part, warehouse=self.store).update(quantity=0)   # 다 써 버린 LOT
        self.assertIn('이 LOT 재고가 남아 있지 않습니다', self.page(tab='defect', dq=self.part.part_no))

    def test_defect_tab_opens_first_and_the_ship_tab_keeps_its_content(self):
        _, origin = self.receive(1000)
        self.judge(origin, good=990, bad=10)
        first = self.page()                                               # 메뉴로 들어오면 불량 등록 탭
        self.assertIn('불량이 발견된 품번이나 LOT를 검색해 주세요', first)
        self.assertNotIn('선택 항목 반출 확정', first)
        self.assertLess(first.index('?tab=defect'), first.index('?tab=ship'))   # 탭 순서도 불량 등록이 먼저
        for ship in (self.page(tab='ship'), self.page(q=self.part.part_no), self.page(page=1)):   # 예전 주소 포함
            self.assertIn('선택 항목 반출 확정', ship)
            self.assertIn('반출 이력', ship)

    def test_shipping_returns_to_the_ship_tab(self):
        _, origin = self.receive(1000)
        self.judge(origin, good=990, bad=10)
        case = ReturnLog.objects.get(source_incoming=origin)
        response = self.client.post(reverse('material:stock_return'), {
            'case_ids': [case.pk], f'quantity_{case.pk}': 10, 'request_key': str(uuid.uuid4())})
        self.assertRedirects(response, reverse('material:stock_return') + '?tab=ship')
        self.assertEqual(self.stock(self.bad), D(0))


class IntegratedPriceOnlyTests(LateDefectBase):
    """ERP 단가의 기준은 통합단가다. 거래처단가·품목단가는 찾지 않는다."""

    def test_only_the_integrated_price_is_asked_and_the_latest_applied_one_wins(self):
        from material.erp_api import fetch_erp_item_price
        rows = {'resultData': [
            {'useYn': '1', 'unitUm': 120, 'vatUm': 132, 'appDt': '20260101'},
            {'useYn': '1', 'unitUm': 150, 'vatUm': 165, 'appDt': '20261101'},
            {'useYn': '1', 'unitUm': 999, 'vatUm': 1099, 'appDt': '20991231'},   # 아직 적용 전인 단가
            {'useYn': '0', 'unitUm': 777, 'vatUm': 855, 'appDt': '20261120'},    # 사용 안 함
        ]}
        with patch('material.erp_api.call_erp_api', return_value=(True, rows, None)) as call:
            self.assertEqual(fetch_erp_item_price('RM-P1', 'V001'), (150.0, 165.0))
        self.assertEqual([c.args[0] for c in call.call_args_list], ['/apiproxy/api20A00S01801'])

    def test_no_integrated_price_means_not_registered(self):
        from material.erp_api import fetch_erp_item_price
        with patch('material.erp_api.call_erp_api', return_value=(True, {'resultData': []}, None)) as call:
            self.assertEqual(fetch_erp_item_price('RM-P1', 'V001'), (0, 0))
        self.assertEqual(call.call_count, 1)


class PricePreviewTests(PriceReregistrationTests):
    """단가 재반영 미리 보기: 누르기 전에 현재 ERP 단가 → 통합단가 → 차액을 보여 주고, 아무것도 바꾸지 않는다."""

    def preview(self, *ids):
        import json
        self.client.force_login(self.admin)
        return self.client.post(reverse('material:receipt_price_preview'), json.dumps({'ids': list(ids)}),
                                content_type='application/json').json()['rows']

    def registered(self, price=100):
        """단가 price로 ERP에 등록까지 끝난 합격 입고."""
        origin, ok_move = self.accepted_receipt()
        self.price.return_value = (price, price * 1.1)
        self.assertTrue(self.reprice(ok_move)['success'])
        MaterialTransaction.objects.filter(pk=ok_move.pk).update(erp_incoming_no='RV-1', erp_sync_status='SUCCESS')
        return origin, ok_move

    def test_changed_price_shows_the_difference_and_changes_nothing(self):
        origin, ok_move = self.registered(100)
        self.defect(origin, self.store, 5)                                  # ERP 수량은 995개
        MaterialTransaction.objects.filter(pk=ok_move.pk).update(erp_incoming_no='RV-1', erp_sync_status='SUCCESS')
        jobs_before = self.jobs(ok_move).count()
        self.price.return_value = (120, 132)
        row = self.preview(ok_move.pk)[0]
        self.assertEqual((row['status'], row['quantity'], row['current'], row['new'], row['diff']),
                         ('change', 995.0, 100.0, 120, 19900.0))
        self.assertEqual(self.jobs(ok_move).count(), jobs_before)           # 조회만: 전송 요청이 생기지 않는다
        self.assertEqual(MaterialTransaction.objects.get(pk=ok_move.pk).erp_incoming_no, 'RV-1')

    def test_rows_that_need_no_change_or_cannot_change_say_why(self):
        _, same = self.registered(100)
        row = self.preview(same.pk)[0]
        self.assertEqual((row['status'], row['note']), ('same', '변동 없음'))
        self.price.return_value = (0, 0)
        self.assertEqual(self.preview(same.pk)[0]['status'], 'no_price')
        plain_move = MaterialTransaction.objects.create(
            transaction_no='MV-PLAIN', transaction_type='TRANSFER', part=self.part, quantity=1,
            warehouse_from=self.store, warehouse_to=self.line)
        self.assertEqual(self.preview(plain_move.pk)[0]['status'], 'blocked')

    def test_unregistered_receipt_is_a_new_registration_and_one_price_lookup_serves_many_rows(self):
        origin, ok_move = self.accepted_receipt()                           # ERP 번호 없음
        self.price.reset_mock()
        self.price.return_value = (120, 132)
        rows = self.preview(ok_move.pk, origin.pk)
        self.assertEqual([r['status'] for r in rows], ['new', 'new'])       # 원본 입고를 골라도 합격 이동으로 본다
        self.assertEqual(self.price.call_count, 1)                          # 같은 품번·거래처는 한 번만 조회

    def test_screen_keeps_price_actions_out_of_sight_until_a_row_is_checked(self):
        self.accepted_receipt()
        self.client.force_login(self.admin)
        html = self.client.get(reverse('material:incoming_history')).content.decode()
        self.assertIn('id="selectionBar" class="d-none"', html)
        self.assertIn('단가 재반영 미리 보기', html)
        self.assertNotIn('통합단가만 적용', html)                             # 항상 통합단가라 스위치가 없다
        self.assertNotIn('useIntegratedOnly', html)

    # ── 최근 입고단가: 같은 품번·공급처의 가장 최근 입고 단가로 재반영 ──
    def earlier_receipt(self, no, days_ago, erp_no, kind='IN_MANUAL', vendor=None):
        from datetime import timedelta
        from django.utils import timezone
        return MaterialTransaction.objects.create(
            transaction_no=no, transaction_type=kind, part=self.part, quantity=500, warehouse_to=self.store,
            vendor=vendor or self.vendor, date=timezone.now() - timedelta(days=days_ago), erp_incoming_no=erp_no)

    def erp_lines(self, table):
        """입고번호별 ERP 전표 줄을 돌려주는 가짜 조회."""
        return patch('material.erp_api.fetch_erp_incoming_detail',
                     side_effect=lambda number: (True, table.get(number, []), None))

    def preview_recent(self, pk):
        import json
        self.client.force_login(self.admin)
        return self.client.post(reverse('material:receipt_price_preview'), json.dumps({'ids': [pk], 'recent': True}),
                                content_type='application/json').json()['rows'][0]

    def test_recent_price_comes_from_the_latest_receipt_of_the_same_part_and_vendor(self):
        from orders.models import Vendor
        _, ok_move = self.accepted_receipt()
        other_vendor = Vendor.objects.create(name='다른 공급처', code='V-OTHER', erp_code='TR-B')
        self.earlier_receipt('OLD', 30, 'RV-OLD')
        self.earlier_receipt('NEW', 3, 'RV2612000009-2', kind='IN_ERP')          # ERP에서 온 입고: 번호-순번
        self.earlier_receipt('OTHER', 1, 'RV-OTHER', vendor=other_vendor)       # 공급처가 다르면 보지 않는다
        self.price.return_value = (0, 0)                                         # 통합단가는 없다
        table = {'RV-OLD': [{'itemCd': self.part.part_no, 'rcvSq': 1, 'rcvUm': 90, 'vatUm': 99}],
                 'RV2612000009': [{'itemCd': 'ELSE', 'rcvSq': 1, 'rcvUm': 5, 'vatUm': 5.5},
                                  {'itemCd': self.part.part_no, 'rcvSq': 2, 'rcvUm': 130, 'vatUm': 143}],
                 'RV-OTHER': [{'itemCd': self.part.part_no, 'rcvSq': 1, 'rcvUm': 777, 'vatUm': 855}]}
        with self.erp_lines(table):
            row = self.preview_recent(ok_move.pk)
            self.assertEqual(row['status'], 'no_price')
            self.assertEqual((row['recent']['price'], row['recent']['erp_no'], row['recent']['source']),
                             (130.0, 'RV2612000009', 'ERP'))
            self.assertNotIn('recent', self.preview(ok_move.pk)[0])              # 여러 건 미리 보기는 찾지 않는다
            self.price.reset_mock()
            result = self.reprice(ok_move, price_source='recent', expected_price=130)
        self.assertTrue(result['success'], result)
        detail = self.jobs(ok_move).last().payload['detail'][0]
        self.assertEqual((detail['rcvUm'], detail['vatUm']), (130, 143.0))
        self.price.assert_not_called()                                           # 통합단가는 조회하지 않는다
        from material.models import ERPIncomingEvent
        self.assertIn('최근입고단가', ERPIncomingEvent.objects.filter(action='PRICE').latest('pk').message)

    def test_recent_price_refuses_when_there_is_none_or_it_changed_since_shown(self):
        _, ok_move = self.accepted_receipt()
        jobs_before = self.jobs(ok_move).count()
        with self.erp_lines({}):
            self.assertIsNone(self.preview_recent(ok_move.pk)['recent'])
            none = self.reprice(ok_move, price_source='recent')
        self.assertFalse(none['success'])
        self.assertIn('최근 입고 단가를 찾지 못했습니다', none['error'])
        self.earlier_receipt('OLD', 30, 'RV-OLD')
        with self.erp_lines({'RV-OLD': [{'itemCd': self.part.part_no, 'rcvSq': 1, 'rcvUm': 90, 'vatUm': 99}]}):
            moved = self.reprice(ok_move, price_source='recent', expected_price=80)
        self.assertFalse(moved['success'])
        self.assertIn('화면에 보인 값과 다릅니다', moved['error'])
        self.assertEqual(self.jobs(ok_move).count(), jobs_before)                # 아무 요청도 생기지 않는다

    def test_recent_price_falls_back_to_what_scm_sent_when_erp_cannot_be_read(self):
        _, first = self.registered(100)                                          # SCM이 단가 100으로 등록한 입고
        _, second = self.accepted_receipt()
        with patch('material.erp_api.fetch_erp_incoming_detail', return_value=(False, None, 'timeout')):
            recent = self.preview_recent(second.pk)['recent']
        self.assertEqual((recent['price'], recent['erp_no'], recent['source']), (100.0, 'RV-1', 'SCM 기록'))

    def test_detail_window_has_one_price_button_with_three_choices(self):
        self.accepted_receipt()
        self.client.force_login(self.admin)
        html = self.client.get(reverse('material:incoming_history')).content.decode()
        self.assertIn('id="btnPriceEdit"', html)
        for choice in ('priceSrcUnified', 'priceSrcRecent', 'priceSrcManual'):
            self.assertIn(f'id="{choice}"', html)
        self.assertNotIn('id="btnReregister"', html)
        self.assertNotIn('id="btnManualToggle"', html)


class UnregisteredFirstTests(LateDefectBase):
    """입고 내역 조회: ERP 미등록(느낌표) 건은 오래된 것이라도 맨 위에 나온다."""

    def test_unregistered_receipts_come_before_newer_registered_ones(self):
        from datetime import timedelta
        from django.utils import timezone
        now = timezone.now()
        rows = [('OLD-MISSING', 30, None), ('NEW-OK', 0, 'RV-1'), ('MID-BLANK', 10, ''), ('MID-OK', 5, 'RV-2')]
        for no, days_ago, erp_no in rows:
            MaterialTransaction.objects.create(
                transaction_no=no, transaction_type='IN_MANUAL', part=self.part, quantity=1, warehouse_to=self.store,
                date=now - timedelta(days=days_ago), erp_incoming_no=erp_no)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('material:incoming_history')).context['page_obj']
        self.assertEqual([t.transaction_no for t in page], ['MID-BLANK', 'OLD-MISSING', 'NEW-OK', 'MID-OK'])
