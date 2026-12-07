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

    def test_stock_move_part_field_uses_the_shared_search(self):
        response = self.client.get(reverse('material:stock_move'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'window.ErpSearchPick = {attach: attach', count=1)
        self.assertContains(response, 'ErpSearchPick.attach(partInput')
        self.assertContains(response, 'url: "%s"' % reverse('material:api_part_search'))
        self.assertNotContains(response, 'partSearchDropdown')                  # 화면에 따로 만들어 둔 옛 목록은 남기지 않는다
        self.assertNotContains(response, 'selectPart(')

    def test_part_search_answers_in_the_shape_the_shared_search_reads(self):
        Part.objects.create(part_no='PK-100', part_name='Pick <b>Case</b>')
        Part.objects.create(part_no='PK-200', part_name='Other')
        url = reverse('material:api_part_search')
        found = json.loads(self.client.get(url, {'q': 'pk-1'}).content)
        self.assertEqual([(row['part_no'], row['part_name']) for row in found['results']], [('PK-100', 'Pick <b>Case</b>')])
        by_name = json.loads(self.client.get(url, {'q': 'other'}).content)      # 품명으로도 찾는다
        self.assertEqual([row['part_no'] for row in by_name['results']], ['PK-200'])
        self.assertEqual(json.loads(self.client.get(url, {'q': 'p'}).content), {'results': []})   # 두 글자부터 찾는다
