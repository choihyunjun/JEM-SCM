"""단가 재반영 결과를 그 자리에서 알려 준다: 저장 직후 ERP 전송이 끝나므로 '연동 관리에서 확인'으로 미루지 않는다."""
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from orders.models import Part, Vendor
from .models import ERPIncomingOperation as Operation, MaterialTransaction, Warehouse

REGISTER, DELETE = '/apiproxy/api20A02I00201', '/apiproxy/api20A02D00201'


@override_settings(ERP_ENABLED=True, ERP_COMPANY_CODE='TEST', ERP_OUTBOX_AUTODISPATCH=True)
class RepriceResultTests(TransactionTestCase):
    def setUp(self):
        self.admin = User.objects.create(username='price-admin', is_superuser=True, is_staff=True)
        self.vendor = Vendor.objects.create(code='PV', name='Price vendor', erp_code='TR-P')
        self.part = Part.objects.create(part_no='RP-1', part_name='Reprice part', vendor=self.vendor)
        self.store = Warehouse.objects.create(code='4200', name='Material')
        self.trx = MaterialTransaction.objects.create(
            transaction_no='RP-IN', transaction_type='IN_MANUAL', part=self.part, vendor=self.vendor,
            quantity=100, warehouse_to=self.store, actor=self.admin)
        self.client.force_login(self.admin)

    def reprice(self, answers):
        """answers: ERP 주소별 가짜 응답. 부른 주소 순서도 함께 돌려준다."""
        called = []

        def erp(endpoint, body):
            called.append(endpoint)
            return answers[endpoint]
        with patch('material.erp_api.call_erp_api', side_effect=erp):
            result = self.client.post(reverse('material:reregister_erp_price', args=[self.trx.pk]),
                                      json.dumps({'unit_price': '120'}), content_type='application/json').json()
        return result, called

    def test_success_is_reported_right_away_with_the_new_erp_number(self):
        MaterialTransaction.objects.filter(pk=self.trx.pk).update(erp_incoming_no='RV-OLD', erp_sync_status='SUCCESS')
        result, called = self.reprice({DELETE: (True, {}, None), REGISTER: (True, {'resultData': 'RV-NEW'}, None)})
        self.assertEqual(called, [DELETE, REGISTER])                       # 삭제 후 등록, 요청 안에서 끝난다
        self.assertTrue(result['success'], result)
        self.assertNotIn('pending', result)
        self.assertEqual(result['new_erp_no'], 'RV-NEW')
        self.assertIn('재반영 완료', result['message'])
        self.assertIn('RV-NEW', result['message'])
        self.assertNotIn('연동 관리', result['message'])
        self.trx.refresh_from_db()
        self.assertEqual(self.trx.erp_incoming_no, 'RV-NEW')

    def test_unclear_erp_answer_is_reported_as_needing_a_check(self):
        result, _ = self.reprice({REGISTER: (False, None, 'ERP timeout')})
        self.assertFalse(result['success'])
        self.assertTrue(result['changed'])                                  # 이미 보냈으니 화면이 다시 보내지 않게 한다
        self.assertIn('ERP timeout', result['error'])
        self.assertIn('연동 관리', result['error'])
        self.assertEqual(Operation.objects.get(kind='REGISTER').status, 'REVIEW')

    def test_registration_waits_when_the_old_receipt_could_not_be_deleted(self):
        MaterialTransaction.objects.filter(pk=self.trx.pk).update(erp_incoming_no='RV-OLD', erp_sync_status='SUCCESS')
        result, called = self.reprice({DELETE: (False, None, '마감된 전표')})
        self.assertEqual(called, [DELETE])                                  # 삭제가 안 됐으면 새로 등록하지 않는다
        self.assertTrue(result['pending'])
        self.assertIn('RV-OLD', result['message'])
        self.assertIn('마감된 전표', result['message'])
