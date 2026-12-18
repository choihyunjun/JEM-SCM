"""공용 검색 기능(_search_pick_script.html): 붙인 화면이 같은 한 벌을 쓰는지, 서버 검색이 주는 자료 모양이 맞는지.

목록을 띄우고 Tab·Enter로 고르는 동작 자체는 브라우저에서 돌아가므로 여기서는 화면에 실리는 내용만 고정한다.
"""
import json

from django.contrib.auth.models import User
from django.template.loader import get_template, render_to_string
from django.test import TestCase
from django.urls import reverse

from orders.models import Part, Vendor


class SearchPickTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username='pick-test', is_superuser=True))

    def test_shared_script_is_made_once_and_never_puts_data_in_as_html(self):
        html = render_to_string('_search_pick_script.html')
        self.assertIn('window.ErpSearchPick = {attach: attach', html)
        self.assertIn('if (window.ErpSearchPick) { return; }', html)            # 한 화면에 두 번 들어와도 한 번만 만든다
        self.assertNotIn('innerHTML', html)                                     # 품번·품명은 글자로만 넣는다
        # 파일 맨 위의 설명 글이 화면에 찍히지 않는다 (2026-12-07: 여러 줄 {# #} 설명이 화면 아래에 글자로 나왔다)
        self.assertTrue(html.lstrip().startswith('<style>'), html[:80])
        self.assertNotIn('{#', html)
        self.assertNotIn('공용 검색 기능', html)

    def test_stock_move_part_field_uses_the_shared_search(self):
        response = self.client.get(reverse('material:stock_move'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
        self.assertContains(response, 'ErpSearchPick.attach(partInput')
        self.assertContains(response, 'url: "%s"' % reverse('material:api_part_search'))
        self.assertNotContains(response, 'partSearchDropdown')                  # 화면에 따로 만들어 둔 옛 목록은 남기지 않는다
        self.assertNotContains(response, 'selectPart(')

    def test_process_tag_form_part_field_uses_the_shared_search(self):
        response = self.client.get(reverse('material:process_tag_form'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
        self.assertContains(response, 'ErpSearchPick.attach(selectedPartNo')
        self.assertContains(response, 'url: "%s"' % reverse('material:api_part_search'))
        for gone in ('partSearchModal', 'openPartSearchModal', 'selectPart('):   # 따로 뜨던 검색 창은 남기지 않는다
            self.assertNotContains(response, gone)

    def test_registration_screens_no_longer_open_their_own_search_popups(self):
        # 2026-12-18: 협력사·품번·직원을 팝업 창이나 화면마다 따로 만든 목록으로 찾던 화면들을 공용 검색 기능으로 바꿨다.
        gone = ('SearchModal', 'openVendorSearchModal', 'searchVendor(', 'searchParts(', 'searchEmployees(',
                'searchOrganization(', 'searchAssignee(', 'autocomplete-list', 'vendor-link-dropdown', 'vl-dropdown',
                'userSearchResults')
        pages = [
            ('qms:capa_create', 'api_organization_search'), ('qms:nc_create', 'api_organization_search'),
            ('qms:isir_create', 'api_organization_search'), ('qms:rating_create', 'api_organization_search'),
            ('qms:claim_create', 'api_part_search'), ('qms:m4_create', 'api_employee_search'),
            ('user_manage', 'api_organization_search'), ('vendor_manage', 'vendor_search_users'),
            ('admin_app:notification_manage', 'api_employee_search'), ('material:bom_calculate', None),
        ]
        for name, search in pages:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
                if search:
                    self.assertContains(response, 'url: "%s"' % reverse(search))
                for word in gone:
                    if name == 'admin_app:notification_manage' and word == 'SearchModal':
                        continue                                                # 수신자 추가 창 자체는 그대로 둔다 (안의 검색만 바꿨다)
                    self.assertNotContains(response, word)
        # 띄우려면 자료가 있어야 하는 화면은 파일 내용으로 확인한다
        for template in ('qms/nc_detail.html', 'order_upload.html'):
            with self.subTest(template=template):
                with open(get_template(template).origin.name, encoding='utf-8') as source:
                    text = source.read()
                self.assertIn('{% include "_search_pick_script.html" %}', text)
                for word in gone:
                    self.assertNotIn(word, text)

    def test_user_search_for_vendor_link_answers_under_the_name_the_screen_reads(self):
        User.objects.create(username='link-me', first_name='Kim')
        found = json.loads(self.client.get(reverse('vendor_search_users'), {'q': 'link'}).content)
        self.assertIn('link-me', [row['username'] for row in found['users']])    # 화면은 listKey: 'users'로 읽는다
        self.assertTrue(all('id' in row for row in found['users']))

    def test_transfer_history_filter_box_is_marked_for_the_shared_search(self):
        response = self.client.get(reverse('material:transfer_history'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
        self.assertContains(response, 'data-search-pick="filter" data-search-url="%s"' % reverse('api_part_search'))
        self.assertContains(response, "querySelectorAll('input[data-search-pick]')")    # 표시가 있는 칸에 저절로 붙는다

    # 품번 조회 칸이 있는 목록 화면 전부: (주소 이름, 그 화면의 조회 칸 수, 주소 뒤에 붙일 값)
    FILTER_SCREENS = [
        ('material:bom_list', 1), ('material:incoming_history', 1), ('material:inventory_summary', 1),
        ('material:manual_incoming', 1), ('material:manual_outgoing', 1), ('material:outgoing_history', 1),
        ('material:raw_material_expiry', 1), ('material:raw_material_expiry', 1, {'tab': 'used'}),   # 탭마다 조회 칸이 하나씩
        ('material:stock_check', 1), ('material:stock_list', 1),
        ('material:stock_move', 1), ('material:transaction_history', 1), ('material:transfer_history', 1),
        ('material:transfer_request_list', 1),
        ('demand_manage', 1), ('incoming_list', 1), ('inventory_list', 1), ('label_list', 1), ('order_list', 1),
        ('part_list', 1),
        ('qms:import_inspection_list', 1), ('qms:inspection_attachment_list', 1), ('qms:isir_list', 1),
        ('qms:m4_list', 1), ('qms:nc_list', 1), ('qms:outgoing_list', 1), ('qms:voc_list', 1),
    ]

    def test_every_list_screen_marks_its_part_filter_box(self):
        mark = 'data-search-pick="filter" data-search-url="%s"' % reverse('api_part_search')
        for name, boxes, *rest in self.FILTER_SCREENS:
            query = rest[0] if rest else {}
            with self.subTest(screen=name, query=query):
                response = self.client.get(reverse(name), query)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertEqual(html.count('window.ErpSearchPick = {attach: attach'), 1)    # 공용 기능은 한 벌만 실린다
                self.assertEqual(html.count(mark), boxes)
                self.assertNotIn('{#', html)                                                # 설명 글이 화면에 찍히지 않는다
                self.assertNotIn('endcomment', html)

    def test_screens_that_had_their_own_list_now_use_the_shared_one(self):
        # 재료 이동 요청·품목 마스터 관리는 화면마다 따로 만든 목록을 쓰고 있었다 (자료를 HTML로 그대로 끼워 넣던 코드)
        requests = self.client.get(reverse('material:transfer_request_list')).content.decode()
        for gone in ('reqSearchDropdown', 'selectReqPart'):
            self.assertNotIn(gone, requests)
        parts = self.client.get(reverse('part_list')).content.decode()
        for gone in ('partSearchDropdown', 'selectPart('):
            self.assertNotIn(gone, parts)
        self.assertIn('data-search-note="vendor_name"', parts)                  # 품목 마스터의 목록에는 업체명도 계속 보인다
        self.assertIn('input.dataset.searchNote', parts)
        vendor = Vendor.objects.create(name='Pick Vendor', code='PV01')
        Part.objects.create(part_no='PK-300', part_name='Noted', vendor=vendor)
        found = json.loads(self.client.get(reverse('api_part_search'), {'q': 'pk-3'}).content)
        self.assertEqual([(row['part_no'], row['vendor_name']) for row in found['results']], [('PK-300', 'Pick Vendor')])

    def test_registration_screens_pick_parts_with_the_shared_search(self):
        """품번을 치면 화면마다 따로 만든 목록이 뜨던 등록 화면 6곳: 공용 검색 기능을 쓰고, 옛 목록 코드는 남지 않는다."""
        screens = [                                     # (화면, 붙인 입력 칸, 없어져야 할 옛 코드)
            ('material:manual_incoming', "getElementById('inputPart'), {", ('partSearchResults', '_partResultsEl')),
            ('material:manual_outgoing', "getElementById('inputPart'), {", ('list="partOptions"',)),
            ('material:transfer_request_create', 'ErpSearchPick.attach(searchInput', ('id="suggestions"', 'showSuggestions')),
            ('material:raw_material_setting', 'ErpSearchPick.attach(searchInput', ('partSearchResults', 'searchResults.')),
            ('material:production_lot_item_list', 'ErpSearchPick.attach(searchInput', ('partSearchResults', 'searchResults.')),
            ('material:lot_allocation', 'ErpSearchPick.attach(inlineInput', ('partSearchDropdown', 'dropdown.')),
        ]
        for name, attached, gone in screens:
            with self.subTest(screen=name):
                page = self.client.get(reverse(name)).content.decode()
                self.assertIn('window.ErpSearchPick = ', page)
                self.assertIn('ErpSearchPick.attach(', page)
                self.assertIn(attached, page)
                for old in gone:
                    self.assertNotIn(old, page)
                self.assertNotIn('{#', page)
        # 여러 품번을 이어서 고르는 칸(LOT 별도 적용)은 고른 뒤에도 커서가 그 칸에 남는다
        self.assertIn('stay: true', self.client.get(reverse('material:lot_allocation')).content.decode())
        script = render_to_string('_search_pick_script.html')
        self.assertIn('!options.stay', script)
        self.assertIn('options.limit', script)

    def test_filter_box_search_works_for_staff_who_only_have_that_screen(self):
        # 조회 칸의 목록은 화면 권한과 상관없이 로그인한 직원이면 뜬다 (재고 조회 권한이 없어도)
        Part.objects.create(part_no='PK-100', part_name='Pick Case')
        staff = User.objects.create(username='history-only')
        staff.profile.role = 'STAFF'
        staff.profile.can_wms_transfer_history = True
        staff.profile.save()
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse('material:transfer_history')).status_code, 200)
        found = json.loads(self.client.get(reverse('api_part_search'), {'q': 'pk-1'}).content)
        self.assertEqual([(row['part_no'], row['part_name']) for row in found['results']], [('PK-100', 'Pick Case')])
        # 협력사 계정에는 남의 품목이 목록으로 새지 않는다 (자기 품목만, 연결이 없으면 아무것도)
        self.client.force_login(User.objects.create(username='vendor-user'))    # 새 계정의 기본 역할은 협력사
        self.assertEqual(json.loads(self.client.get(reverse('api_part_search'), {'q': 'pk-1'}).content), {'results': []})

    def test_part_search_answers_in_the_shape_the_shared_search_reads(self):
        Part.objects.create(part_no='PK-100', part_name='Pick <b>Case</b>')
        Part.objects.create(part_no='PK-200', part_name='Other')
        url = reverse('material:api_part_search')
        found = json.loads(self.client.get(url, {'q': 'pk-1'}).content)
        self.assertEqual([(row['part_no'], row['part_name']) for row in found['results']], [('PK-100', 'Pick <b>Case</b>')])
        by_name = json.loads(self.client.get(url, {'q': 'other'}).content)      # 품명으로도 찾는다
        self.assertEqual([row['part_no'] for row in by_name['results']], ['PK-200'])
        self.assertEqual(json.loads(self.client.get(url, {'q': 'p'}).content), {'results': []})   # 두 글자부터 찾는다
