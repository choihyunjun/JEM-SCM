"""2026-12-17 권한 점검에서 나온 구멍: 로그인만 하면 열리던 주소들."""
import json

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from orders.models import Part, UserProfile, Vendor
from .models import ProcessTag


def person(name, role='STAFF', kind='INTERNAL', **perms):
    user = User.objects.create_user(name, password='x', first_name='홍길동')
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.role, profile.account_type = role, kind
    for field, value in perms.items():
        setattr(profile, field, value)
    profile.save()
    return user


class LoginOnlyGapTests(TestCase):
    def setUp(self):
        self.vendor = person('gap_vendor', 'VENDOR', 'VENDOR')
        self.staff = person('gap_staff')
        owner = Vendor.objects.create(name='시험업체', code='V-GAP')
        Part.objects.create(part_no='GAP-001', part_name='시험품', part_group='사출', vendor=owner)

    def test_vendor_cannot_open_molding_analytics(self):
        self.client.force_login(self.vendor)
        self.assertRedirects(self.client.get(reverse('material:molding_analytics')), reverse('order_list'),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.post(reverse('material:molding_ai_analysis')).status_code, 403)
        parts = self.client.get(reverse('material:molding_part_production'),
                                {'from': '2026-12-01', 'to': '2026-12-02'})
        self.assertEqual(parts.status_code, 403)

    def test_staff_still_opens_molding_analytics(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('material:molding_analytics')).status_code, 200)
        parts = self.client.get(reverse('material:molding_part_production'),
                                {'from': '2026-12-01', 'to': '2026-12-02'})
        self.assertEqual(parts.status_code, 200)

    def test_tag_print_needs_lot_allocation_permission(self):
        items = json.dumps([{'part_no': 'GAP-001', 'lot_no': '2026-12-01', 'quantity': 10, 'copies': 1}])
        self.client.force_login(self.staff)
        self.client.post(reverse('material:lot_allocation_print'), {'items': items})
        self.assertEqual(ProcessTag.objects.count(), 0)

    def test_stock_lookup_needs_transfer_request_permission(self):
        url = reverse('material:api_transfer_request_stock')
        for user in (self.vendor, self.staff):
            self.client.force_login(user)
            response = self.client.get(url, {'part_no': 'GAP-001'})
            self.assertEqual(response.status_code, 302)
        allowed = person('gap_mover', can_wms_transfer_request=True)
        self.client.force_login(allowed)
        self.assertTrue(self.client.get(url, {'part_no': 'GAP-001'}).json()['ok'])

    def test_vendor_cannot_search_employees(self):
        url = reverse('api_employee_search')
        self.client.force_login(self.vendor)
        self.assertEqual(self.client.get(url, {'q': '홍길동'}).json()['results'], [])
        self.client.force_login(self.staff)
        self.assertTrue(self.client.get(url, {'q': '홍길동'}).json()['results'])
        reviewer = person('gap_vendor_4m', 'VENDOR', 'VENDOR', can_qms_4m_edit=True)
        self.client.force_login(reviewer)
        self.assertTrue(self.client.get(url, {'q': '홍길동'}).json()['results'])
