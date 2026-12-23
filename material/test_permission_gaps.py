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
        self.molder = person('gap_molder', can_portal_molding=True)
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

    def test_molding_staff_still_opens_molding_analytics(self):
        self.client.force_login(self.molder)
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


class PortalTeamPermissionTests(TestCase):
    """업무포털은 팀별 칸으로 열린다. 예전 숨은 칸(재고 조회)만으로는 더 열리지 않는다."""

    PAGES = {
        'can_portal_common': 'material:process_tag_form',
        'can_portal_molding': 'material:molding_master_list',
        'can_portal_mold': 'material:mold_repair_list',
        'can_portal_planning': 'material:market_price',
    }

    def test_first_page_opens_for_any_internal_staff_and_shows_only_own_menus(self):
        self.client.force_login(person('portal_budget', can_budget_view=True))
        page = self.client.get(reverse('material:production_main'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, reverse('material:budget'))
        for name in self.PAGES.values():
            self.assertNotContains(page, 'href="%s"' % reverse(name))
        self.client.force_login(person('portal_vendor', 'VENDOR', 'VENDOR'))
        self.assertEqual(self.client.get(reverse('material:production_main')).status_code, 302)

    def test_each_team_box_opens_only_its_own_menus(self):
        for field, own in self.PAGES.items():
            self.client.force_login(person('portal_' + field, **{field: True}))
            for other_field, name in self.PAGES.items():
                code = self.client.get(reverse(name)).status_code
                self.assertEqual(code, 200 if other_field == field else 302, (field, name))
            page = self.client.get(reverse('material:production_main'))
            self.assertContains(page, 'href="%s"' % reverse(own))

    def test_old_hidden_box_alone_no_longer_opens_the_portal_menus(self):
        self.client.force_login(person('portal_old', can_wms_stock_view=True))
        for name in self.PAGES.values():
            self.assertEqual(self.client.get(reverse(name)).status_code, 302, name)

    def test_permission_screen_lists_the_four_boxes(self):
        admin = User.objects.create_superuser('portal_admin', password='x')
        target = person('portal_target')
        self.client.force_login(admin)
        page = self.client.get(reverse('user_permission_manage'), {'user_id': target.pk})
        for field in self.PAGES:
            self.assertContains(page, field)


class TransferApproveBoxTests(TestCase):
    """권한 화면의 「재료 이동 요청 승인」 체크는 [승인권한 관리] 목록과 같은 것을 넣고 뺀다."""

    def setUp(self):
        from .models import TransferRequestApprover
        self.approvers = TransferRequestApprover.objects
        self.admin = User.objects.create_superuser('box_admin', password='x')
        self.target = person('box_target', can_wms_transfer_request=True)
        self.client.force_login(self.admin)
        self.url = reverse('user_permission_manage')

    def save(self, **boxes):
        data = {'action': 'save_permissions', 'user_id': self.target.pk, 'role': boxes.pop('role', 'STAFF')}
        data.update({name: 'on' for name in boxes})
        self.client.post(self.url, data)

    def test_ticking_the_box_makes_an_approver_and_unticking_removes_it(self):
        from .views import _can_approve_transfer
        self.save(can_wms_transfer_request=True, can_wms_transfer_approve=True)
        self.assertTrue(self.approvers.filter(user=self.target).exists())
        self.assertTrue(_can_approve_transfer(self.target))
        page = self.client.get(self.url, {'user_id': self.target.pk})
        self.assertContains(page, 'id="can_wms_transfer_approve"')
        self.assertRegex(page.content.decode(), r'name="can_wms_transfer_approve"[^>]*\n[^>]*checked')
        self.save(can_wms_transfer_request=True)
        self.assertFalse(self.approvers.filter(user=self.target).exists())

    def test_grant_all_and_revoke_all_include_the_approval(self):
        self.client.post(self.url, {'action': 'grant_all', 'user_id': self.target.pk})
        self.assertTrue(self.approvers.filter(user=self.target).exists())
        self.client.post(self.url, {'action': 'revoke_all', 'user_id': self.target.pk})
        self.assertFalse(self.approvers.filter(user=self.target).exists())

    def test_vendor_accounts_never_become_approvers(self):
        self.save(role='VENDOR', can_wms_transfer_approve=True)
        self.assertFalse(self.approvers.exists())

    def test_role_defaults_do_not_carry_the_approval(self):
        from orders.models import RoleDefaultPermission
        self.client.post(self.url, {'action': 'save_role_defaults', 'default_role': 'STAFF',
                                    'default_can_wms_transfer_approve': 'on',
                                    'default_can_wms_transfer_request': 'on'})
        saved = set(RoleDefaultPermission.objects.values_list('permission_field', flat=True))
        self.assertEqual(saved, {'can_wms_transfer_request'})


class HiddenStockBoxTests(TestCase):
    """화면에 없는 '재고 조회/재고 이동·조정' 칸 없이도, 그 기능이 붙은 화면의 권한으로 열린다."""

    def setUp(self):
        owner = Vendor.objects.create(name='시험업체', code='V-HID')
        Part.objects.create(part_no='HID-001', part_name='시험품', part_group='원재료', vendor=owner)

    def opens(self, user, name, **query):
        self.client.force_login(user)
        response = self.client.get(reverse(name), query)
        return response.status_code != 302

    def test_shared_lookups_open_for_any_wms_menu_holder(self):
        mover = person('hid_mover', can_wms_stock_transfer=True)
        self.assertTrue(self.opens(mover, 'material:api_part_search', q='HID'))
        self.assertTrue(self.opens(mover, 'material:api_part_exists', part_no='HID-001'))
        self.assertTrue(self.opens(person('hid_rack', can_wms_storage_rack=True),
                                   'material:api_part_search', q='HID'))
        self.assertTrue(self.opens(person('hid_demand', can_scm_inventory_edit=True),
                                   'material:api_part_search', q='HID'))
        self.assertFalse(self.opens(person('hid_none'), 'material:api_part_search', q='HID'))

    def test_screen_permissions_open_the_features_inside_their_screens(self):
        self.assertTrue(self.opens(person('hid_list', can_wms_stock_list=True), 'material:inventory_summary'))
        self.assertTrue(self.opens(person('hid_floor', can_portal_common=True), 'material:inventory_check_create'))
        self.assertTrue(self.opens(person('hid_erp', can_wms_erp_sync=True), 'material:erp_sync'))
        self.assertFalse(self.opens(person('hid_plain'), 'material:inventory_summary'))

    def test_erp_transfer_apply_button_needs_the_transfer_permission(self):
        viewer = person('hid_layout', can_wms_storage_layout=True)
        self.client.force_login(viewer)
        page = self.client.get(reverse('material:raw_material_layout'), {'view': 'erp'})
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'onclick="applySelected()"')
        mover = person('hid_layout_mover', can_wms_storage_layout=True, can_wms_stock_transfer=True)
        self.client.force_login(mover)
        page = self.client.get(reverse('material:raw_material_layout'), {'view': 'erp'})
        self.assertContains(page, 'onclick="applySelected()"')
