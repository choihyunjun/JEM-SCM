"""출하 마감: 마감한 날의 출하리스트는 넣기·빼기가 막히고, 해제는 본인 비밀번호와 사유가 있어야 하며, 기록이 남는다."""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (CustomerShipItem, CustomerShipListClose, CustomerShipListEvent, CustomerShipListRow,
                     CustomerShipRecord, CustomerShipUpload)
from .shipping_close import unclosed_days

DAY = date(2026, 12, 4)
PASSWORD = 'close-test-pw-1'


class ShippingCloseTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='close-test', is_superuser=True)
        self.user.set_password(PASSWORD)
        self.user.save()
        self.client.force_login(self.user)
        CustomerShipItem.objects.create(customer_part_no='RKC08-12202', part_no='RKC08-12202', part_name='TPA',
                                        box_qty=2500, sort_order=10)
        self.row = CustomerShipListRow.objects.create(ship_date=DAY, part_no='RKC08-12202', lot_date=date(2026, 12, 1),
                                                      quantity=5000)
        # 납품 내역이 하나도 없으면 화면이 "올린 납품 내역이 없습니다"만 보이므로 앞선 날짜의 내역을 하나 둔다
        CustomerShipRecord.objects.create(upload=CustomerShipUpload.objects.create(file_name='before.xlsx'), row_key='k0',
                                          part_no='RKC08-12202', quantity=2500, lot_no='20261101',
                                          lot_date=date(2026, 11, 1), invoice_no='AG0', delivery_seq='000001',
                                          invoice_date=date(2026, 12, 1))
        self.page_url = reverse('material:customer_shipping')
        self.close_url = reverse('material:customer_shipping_list_close')
        self.reopen_url = reverse('material:customer_shipping_list_reopen')

    def close(self, day=DAY):
        return self.client.post(self.close_url, {'ship_date': day.isoformat()}, follow=True)

    def reopen(self, password=PASSWORD, reason='LOT을 잘못 적어 고칩니다'):
        return self.client.post(self.reopen_url, {'ship_date': DAY.isoformat(), 'password': password, 'reason': reason},
                                follow=True)

    def add(self):
        return self.client.post(reverse('material:customer_shipping_list_add'),
                                {'ship_date': DAY.isoformat(), 'part_no': 'RKC08-12202', 'lot_date': '2026-12-02',
                                 'boxes': '1'}, follow=True)

    def remove(self, row=None):
        return self.client.post(reverse('material:customer_shipping_list_delete', args=[(row or self.row).pk]), follow=True)

    def test_closed_day_refuses_adding_and_removing(self):
        page = self.client.get(self.page_url, {'tab': 'list', 'date': DAY.isoformat()})
        self.assertContains(page, '출하 마감')
        self.assertContains(page, 'csListForm')
        self.assertContains(self.close(), '출하리스트를 마감했습니다 (송장 올리기 전)')
        page = self.client.get(self.page_url, {'tab': 'list', 'date': DAY.isoformat()})
        self.assertContains(page, '출하리스트는 마감되었습니다')
        self.assertContains(page, 'csReopenModal')
        self.assertNotContains(page, 'id="csListForm"')                          # 넣는 칸이 없다
        self.assertNotContains(page, reverse('material:customer_shipping_list_delete', args=[self.row.pk]))
        # 화면을 거치지 않고 보내도 막힌다
        self.assertContains(self.add(), '마감되어 줄을 넣을 수 없습니다')
        self.assertContains(self.remove(), '마감되어 줄을 뺄 수 없습니다')
        self.assertEqual(CustomerShipListRow.objects.count(), 1)
        # 다른 날은 영향이 없다
        other = CustomerShipListRow.objects.create(ship_date=date(2026, 12, 7), part_no='RKC08-12202',
                                                   lot_date=date(2026, 12, 2), quantity=2500)
        self.remove(other)
        self.assertEqual(CustomerShipListRow.objects.count(), 1)

    def test_reopen_needs_own_password_and_a_reason(self):
        self.close()
        self.assertContains(self.reopen(password='wrong'), '비밀번호가 맞지 않습니다')
        self.assertContains(self.reopen(reason=' '), '사유를 적어 주세요')
        self.assertTrue(CustomerShipListClose.objects.filter(ship_date=DAY).exists())
        self.assertContains(self.reopen(), '마감을 해제했습니다')
        self.assertFalse(CustomerShipListClose.objects.filter(ship_date=DAY).exists())
        self.assertContains(self.add(), '넣었습니다')                             # 해제하면 다시 고칠 수 있다
        self.remove()
        self.assertContains(self.close(), '출하리스트를 마감했습니다')             # 고친 뒤 다시 마감
        actions = list(CustomerShipListEvent.objects.order_by('id').values_list('action', flat=True))
        self.assertEqual(actions, ['close', 'denied', 'reopen', 'remove', 'close'])
        reopened = CustomerShipListEvent.objects.get(action='reopen')
        self.assertEqual((reopened.reason, reopened.user), ('LOT을 잘못 적어 고칩니다', self.user))
        removed = CustomerShipListEvent.objects.get(action='remove')
        self.assertIn('RKC08-12202 · LOT 2026-12-01 · 5,000개', removed.detail)
        self.assertFalse(CustomerShipListEvent.objects.filter(detail__contains=PASSWORD).exists())   # 비밀번호는 남기지 않는다
        log = self.client.get(self.page_url, {'tab': 'uploads'})
        self.assertContains(log, '출하리스트 기록')
        self.assertContains(log, 'LOT을 잘못 적어 고칩니다')
        self.assertNotContains(log, '{#')

    def test_close_notes_the_invoice_check_and_refuses_an_empty_day(self):
        self.assertContains(self.close(date(2026, 12, 5)), '비어 있어 마감할 수 없습니다')
        upload = CustomerShipUpload.objects.create(file_name='t.xlsx')
        CustomerShipRecord.objects.create(upload=upload, row_key='k1', part_no='RKC08-12202', quantity=7500,
                                          lot_no='20261201', lot_date=date(2026, 12, 1), invoice_no='AG1',
                                          delivery_seq='000001', invoice_date=DAY)
        page = self.client.get(self.page_url, {'tab': 'list', 'date': DAY.isoformat()})
        self.assertContains(page, '송장과 다른 곳이 1곳 있습니다')                # 마감 전에 한 번 알린다 (막지는 않는다)
        self.assertContains(self.close(), '송장과 다른 곳 1곳')
        self.assertIn('송장과 다른 곳 1곳', CustomerShipListEvent.objects.get(action='close').detail)
        self.assertContains(self.close(), '이미 마감되어 있습니다')
        self.assertEqual(CustomerShipListClose.objects.count(), 1)

    def test_past_days_left_open_are_listed(self):
        today = timezone.localdate()
        self.assertEqual(unclosed_days(date(2026, 12, 4)), (0, []))               # 당일은 세지 않는다
        self.assertEqual(unclosed_days(date(2026, 12, 8)), (1, [DAY]))
        page = self.client.get(self.page_url, {'tab': 'list'})
        if DAY < today:
            self.assertContains(page, '마감하지 않은 지난 출하일이 1일')
        self.close()
        self.assertEqual(unclosed_days(date(2026, 12, 8)), (0, []))
        self.assertNotContains(self.client.get(self.page_url, {'tab': 'list'}), '마감하지 않은 지난 출하일')

    def test_view_only_staff_cannot_close_or_reopen(self):
        viewer = User.objects.create(username='close-viewer')
        viewer.set_password(PASSWORD)
        viewer.save()
        viewer.profile.role = 'STAFF'
        viewer.profile.can_wms_customer_ship_view = True
        viewer.profile.save()
        self.client.force_login(viewer)
        self.client.post(self.close_url, {'ship_date': DAY.isoformat()})
        self.assertFalse(CustomerShipListClose.objects.exists())
        self.client.force_login(self.user)
        self.close()
        self.client.force_login(viewer)
        page = self.client.get(self.page_url, {'tab': 'list', 'date': DAY.isoformat()})
        self.assertContains(page, '출하리스트는 마감되었습니다')
        self.assertNotContains(page, 'csReopenModal')
        self.client.post(self.reopen_url, {'ship_date': DAY.isoformat(), 'password': PASSWORD, 'reason': '고칩니다'})
        self.assertTrue(CustomerShipListClose.objects.exists())
