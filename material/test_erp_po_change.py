"""원재료 발주 화면 「발주 취소·수정」 탭. ERP는 가짜로 바꿔 부른다."""
import json
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from orders.models import Part, UserProfile, Vendor
from . import erp_po_change
from .models import ErpPurchaseOrder, ErpPurchaseOrderChange, ErpPurchaseOrderLine, ErpPurchaseOrderRequest


class FakeErp:
    """PO1(이 화면에서 등록, 두 줄)과 PO9(ERP에서 넣은 발주)를 돌려주고, 쓰기 요청을 모아 둔다."""

    def __init__(self):
        self.writes, self.fail = [], {}
        self.headers = {'PO1': {'poNb': 'PO1', 'vatFg': '0', 'exchCd': 'KRW'}, 'PO9': {'poNb': 'PO9', 'vatFg': '0'}}
        self.details = {
            'PO1': [{'itemCd': 'ZR1', 'poSq': 1, 'poQt': 500, 'poUm': 2500, 'umFg': '1', 'rcvQt': 0, 'exchCd': 'KRW', 'qcFg': '0'},
                    {'itemCd': 'ZR2', 'poSq': 2, 'poQt': 200, 'poUm': 1000, 'rcvQt': 0}],
            'PO9': [{'itemCd': 'ZR1', 'poSq': 1, 'poQt': 100, 'rcvQt': 0}],
        }

    def __call__(self, api, body):
        if api == erp_po_change.HEADER_API:
            return True, {'resultData': list(self.headers.values())}, None
        if api == erp_po_change.DETAIL_API:
            return True, {'resultData': self.details.get(body['poNb'], [])}, None
        self.writes.append((api, body))
        if api in self.fail:
            return self.fail[api]
        if api == erp_po_change.DELETE_API:
            self.headers.pop(body['poNb']); self.details.pop(body['poNb'])
        elif api == erp_po_change.DELETE_LINE_API:
            self.details[body['poNb']] = [r for r in self.details[body['poNb']] if r['poSq'] != body['poSq']]
        elif api == erp_po_change.ADD_LINE_API:
            self.details[body['keyNb']].append({'itemCd': body['itemCd'], 'poSq': body['poSq'], 'poQt': body['poQt'], 'rcvQt': 0})
        return True, {'resultCode': 0, 'resultData': None}, None


class PoChangeTests(TestCase):
    def setUp(self):
        vendor = Vendor.objects.create(name='대휘폴리머', code='V1', erp_code='00123')
        for code in ('ZR1', 'ZR2'):
            Part.objects.create(part_no=code, part_name=f'{code} 재료', vendor=vendor)
        self.due = timezone.localdate() + timedelta(days=10)
        self.admin = User.objects.create(username='admin', is_superuser=True, is_staff=True)
        order = ErpPurchaseOrder.objects.create(po_no='PO1', po_date=timezone.localdate(), vendor_code='00123', erp_modified='x')
        ErpPurchaseOrderLine.objects.create(order=order, seq=1, part_no='ZR1', quantity=500, due_date=self.due, open=True)
        ErpPurchaseOrderLine.objects.create(order=order, seq=2, part_no='ZR2', quantity=200, due_date=self.due, open=True)
        ErpPurchaseOrderRequest.objects.create(token='t1', user=self.admin, vendor_code='00123', vendor_name='대휘폴리머',
                                               status=ErpPurchaseOrderRequest.DONE, po_no='PO1')
        other = ErpPurchaseOrder.objects.create(po_no='PO9', po_date=timezone.localdate())
        ErpPurchaseOrderLine.objects.create(order=other, seq=1, part_no='ZR1', quantity=100, open=True)
        self.erp = FakeErp()
        patcher = patch.object(erp_po_change, '_call', self.erp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.admin)
        self.n = 0

    def post(self, **data):
        self.n += 1
        response = self.client.post(reverse('material:resin_order_po_change'), json.dumps({'token': f'k{self.n}', **data}),
                                    content_type='application/json')
        return response.json()

    def test_tab_lists_only_orders_made_here(self):
        page = self.client.get(reverse('material:resin_order'), {'view': 'po'})
        self.assertContains(page, 'data-view="po"')
        self.assertContains(page, 'data-po="PO1"')
        self.assertNotContains(page, 'data-po="PO9"')
        self.assertEqual(self.post(action='cancel', po_no='PO9')['status'], 'failed')
        self.assertEqual(self.erp.writes, [])

    def test_orders_start_folded_with_a_summary(self):
        ErpPurchaseOrderLine.objects.filter(order__po_no='PO1', seq=2).update(due_date=timezone.localdate() - timedelta(days=1))
        order = erp_po_change.scm_orders()[0]
        self.assertEqual((order['total'], order['next_due'], order['late']), (700, timezone.localdate() - timedelta(days=1), 1))
        page = self.client.get(reverse('material:resin_order'), {'view': 'po'})
        self.assertContains(page, 'ro-sec fold')
        self.assertContains(page, '2줄 · <b>700 kg</b>')
        self.assertContains(page, 'class="ro-line d-none"', count=2)

    def test_change_records_fold_inside_their_order(self):
        for token, po in (('c1', 'PO1'), ('c2', 'PO7')):
            ErpPurchaseOrderChange.objects.create(token=token, user=self.admin, action='remove', po_no=po, seq=2, part_no='ZR2',
                                                  status=ErpPurchaseOrderChange.DONE)
        self.assertEqual([c.po_no for c in erp_po_change.scm_orders()[0]['changes']], ['PO1'])
        self.assertEqual([c.po_no for c in erp_po_change.recent_changes(exclude=['PO1'])], ['PO7'])
        page = self.client.get(reverse('material:resin_order'), {'view': 'po'}).content.decode()
        body = page[page.index('data-po="PO1"'):page.index('</tbody>', page.index('data-po="PO1"'))]
        self.assertIn('ro-hist', body)
        self.assertIn('기록 1건', body)
        self.assertIn('PO7', page[page.index('지난 취소·수정 기록'):])

    def test_cancel_deletes_the_whole_order_in_erp_and_here(self):
        result = self.post(action='cancel', po_no='PO1')
        self.assertEqual(result['status'], 'done')
        self.assertEqual(self.erp.writes, [(erp_po_change.DELETE_API, {'coCd': self.erp.writes[0][1]['coCd'], 'poNb': 'PO1'})])
        self.assertFalse(ErpPurchaseOrder.objects.filter(po_no='PO1').exists())
        log = ErpPurchaseOrderChange.objects.get()
        self.assertEqual((log.action, log.status, log.user), ('cancel', 'done', self.admin))

    def test_received_lines_block_cancel_and_change(self):
        self.erp.details['PO1'][0]['rcvQt'] = 25
        self.assertIn('입고', self.post(action='cancel', po_no='PO1')['message'])
        self.assertIn('입고', self.post(action='change', po_no='PO1', seq=1, quantity=300, due=self.due.isoformat())['message'])
        self.assertEqual(self.erp.writes, [])
        self.assertTrue(ErpPurchaseOrder.objects.filter(po_no='PO1').exists())

    def test_remove_deletes_one_line(self):
        self.assertEqual(self.post(action='remove', po_no='PO1', seq=2)['status'], 'done')
        self.assertEqual([w[1]['poSq'] for w in self.erp.writes], [2])
        self.assertEqual(list(ErpPurchaseOrderLine.objects.filter(order__po_no='PO1').values_list('seq', flat=True)), [1])
        self.assertIn('발주 취소', self.post(action='remove', po_no='PO1', seq=1)['message'])     # 마지막 줄은 통째로 취소

    def test_change_adds_a_new_line_with_the_same_price_then_removes_the_old_one(self):
        new_due = self.due + timedelta(days=5)
        self.assertEqual(self.post(action='change', po_no='PO1', seq=1, quantity=300, due=new_due.isoformat())['status'], 'done')
        (add_api, added), (del_api, removed) = self.erp.writes
        self.assertEqual(add_api, erp_po_change.ADD_LINE_API)
        self.assertEqual((added['keyNb'], added['poSq'], added['itemCd'], added['poQt'], added['poUm'], added['umFg']),
                         ('PO1', 3, 'ZR1', 300, 2500, '1'))
        self.assertEqual((added['pogAm'], added['pogvAm1'], added['poghAm1'], added['dueDt']),
                         (750000, 75000, 825000, new_due.strftime('%Y%m%d')))
        self.assertEqual((del_api, removed['poSq']), (erp_po_change.DELETE_LINE_API, 1))
        lines = {l.seq: (l.part_no, l.quantity, l.due_date) for l in ErpPurchaseOrderLine.objects.filter(order__po_no='PO1')}
        self.assertEqual(lines, {2: ('ZR2', 200, self.due), 3: ('ZR1', 300, new_due)})
        self.assertEqual(ErpPurchaseOrder.objects.get(po_no='PO1').erp_modified, '')          # 다음 동기화 때 다시 읽는다
        log = ErpPurchaseOrderChange.objects.get()
        self.assertEqual((log.before['quantity'], log.after['quantity']), (500, 300))
        self.assertNotIn('2500', json.dumps([log.before, log.after]))                       # 단가는 남기지 않는다

    def test_change_keeps_both_lines_when_the_old_one_cannot_be_removed(self):
        self.erp.fail[erp_po_change.DELETE_LINE_API] = (False, {'resultCode': 9}, 'ERP 오류')
        result = self.post(action='change', po_no='PO1', seq=1, quantity=300, due=self.due.isoformat())
        self.assertEqual(result['status'], 'half')
        self.assertIn('[줄 삭제]', result['message'])
        self.assertEqual(sorted(ErpPurchaseOrderLine.objects.filter(order__po_no='PO1').values_list('seq', flat=True)), [1, 2, 3])

    def test_change_stops_when_the_new_line_fails(self):
        self.erp.fail[erp_po_change.ADD_LINE_API] = (False, {'resultCode': 9}, 'ERP 오류')
        self.assertEqual(self.post(action='change', po_no='PO1', seq=1, quantity=300, due=self.due.isoformat())['status'], 'failed')
        self.assertEqual([w[0] for w in self.erp.writes], [erp_po_change.ADD_LINE_API])           # 옛 줄은 지우지 않는다
        self.assertEqual(ErpPurchaseOrderLine.objects.filter(order__po_no='PO1').count(), 2)

    def test_same_request_twice_is_sent_once_and_bad_input_is_refused(self):
        url = reverse('material:resin_order_po_change')
        body = json.dumps({'token': 'same', 'action': 'remove', 'po_no': 'PO1', 'seq': 2})
        self.client.post(url, body, content_type='application/json')
        again = self.client.post(url, body, content_type='application/json').json()
        self.assertEqual(again['status'], 'failed')
        self.assertEqual(len(self.erp.writes), 1)
        past = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.assertEqual(self.client.post(url, json.dumps({'token': 'x', 'action': 'change', 'po_no': 'PO1', 'seq': 1, 'quantity': 2.5, 'due': past}),
                                          content_type='application/json').status_code, 400)

    def test_only_people_who_can_register_can_change(self):
        planner = User.objects.create_user('planner', password='x')
        profile, _ = UserProfile.objects.get_or_create(user=planner)
        profile.can_portal_planning = True
        profile.save()
        self.client.force_login(planner)
        page = self.client.get(reverse('material:resin_order'), {'view': 'po'})
        self.assertContains(page, 'data-po="PO1"')
        self.assertNotContains(page, 'data-act="cancel"')
        response = self.client.post(reverse('material:resin_order_po_change'), json.dumps({'token': 'p', 'action': 'cancel', 'po_no': 'PO1'}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.erp.writes, [])
