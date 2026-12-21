from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from orders.models import UserProfile

MOVED_PAGES = ('user_permission_manage', 'user_manage', 'signup_requests', 'part_list', 'vendor_manage',
               'material:erp_stock_manage', 'material:erp_master_sync')


class AdminMenuTests(TestCase):
    """관리 화면은 관리자 페이지 틀 안에서만 열리고, SCM·WMS 옆 메뉴에는 나오지 않는다."""

    def setUp(self):
        self.admin = User.objects.create_superuser('boss', password='x')

    def staff(self, name, **permissions):
        user = User.objects.create_user(name, password='x')
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.role = 'STAFF'
        for permission, value in permissions.items():
            setattr(profile, permission, value)
        profile.save()
        return user

    def test_management_pages_open_inside_the_admin_frame(self):
        self.client.force_login(self.admin)
        for page in MOVED_PAGES:
            response = self.client.get(reverse(page))
            self.assertEqual(response.status_code, 200, page)
            self.assertContains(response, 'class="admin-sidebar"', msg_prefix=page)
            self.assertNotContains(response, 'target="_blank"><i class="bi bi-shield-lock', msg_prefix=page)

    def test_the_scm_side_menu_no_longer_lists_them(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse('order_list')).content.decode()
        self.assertNotIn('class="admin-sidebar"', html)
        for word in ('collapseMaster', 'collapseERP', '기준정보 관리', 'ERP 재고 관리', '거래처 관리'):
            self.assertNotIn(word, html)
        self.assertIn('ERP 발주 적용', html)            # 발주 담당이 쓰는 화면은 SCM에 남는다
        self.assertIn(reverse('admin_app:dashboard'), html)

    def test_staff_see_only_the_admin_pages_they_may_use(self):
        self.client.force_login(self.staff('keeper', can_wms_erp_sync=True))
        response = self.client.get(reverse('admin_app:dashboard'))
        self.assertRedirects(response, reverse('material:erp_stock_manage'))
        html = self.client.get(reverse('material:erp_stock_manage')).content.decode()
        self.assertIn('ERP 마스터 동기화', html)
        for word in ('권한 관리', '사용자 관리', '품목 관리', '알림 설정', '대시보드'):
            self.assertNotIn(word, html)

    def test_people_without_any_admin_page_are_turned_away(self):
        self.client.force_login(self.staff('nobody'))
        self.assertRedirects(self.client.get(reverse('admin_app:dashboard')), reverse('home'), fetch_redirect_response=False)
