"""공용 검색 기능(_search_pick_script.html): 붙인 화면이 같은 한 벌을 쓰는지, 서버 검색이 주는 자료 모양이 맞는지.

목록을 띄우고 Tab·Enter로 고르는 동작 자체는 브라우저에서 돌아가므로 여기서는 화면에 실리는 내용만 고정한다.
"""
import json

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from orders.models import Part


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

    def test_transfer_history_filter_box_is_marked_for_the_shared_search(self):
        response = self.client.get(reverse('material:transfer_history'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
        self.assertContains(response, 'data-search-pick="filter" data-search-url="%s"' % reverse('api_part_search'))
        self.assertContains(response, "querySelectorAll('input[data-search-pick]')")    # 표시가 있는 칸에 저절로 붙는다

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
