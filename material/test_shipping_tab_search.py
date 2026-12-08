"""경신출하관리의 기준정보·해외출하 현황 탭: 조회 칸에 친 글자로 줄을 추리고, 칸은 공용 검색 기능을 쓴다."""
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import CustomerShipItem
from .overseas_orders import overseas_status, read_order_rows, save_order_rows
from .test_customer_shipping import load
from .test_overseas_orders import ORDERS, order_book


class ShippingTabSearchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='tab-search-test', is_superuser=True)
        self.client.force_login(self.user)
        CustomerShipItem.objects.create(customer_part_no='RKC74-K0028', part_no='5161-0439', part_name='LIF 74F TPA',
                                        box_qty=2000, sort_order=10)
        CustomerShipItem.objects.create(customer_part_no='EKC28-K0141', part_no='EKC28-K0141',
                                        part_name='LIF 61M MOVING PLATE', box_qty=2000, sort_order=20)
        save_order_rows(read_order_rows(load(order_book(ORDERS)))[1], self.user)
        self.url = reverse('material:customer_shipping')

    def test_items_tab_finds_by_either_part_number_or_name(self):
        page = self.client.get(self.url, {'tab': 'items'})
        self.assertContains(page, 'id="csTabSearch"')
        self.assertContains(page, 'csTabSearchParts')                        # 공용 검색 기능에 넘길 품번 목록
        self.assertEqual(len(page.context['items']), 2)
        for word, found in (('rkc74', ['5161-0439']), ('5161', ['5161-0439']), ('moving', ['EKC28-K0141']),
                            ('lif', ['5161-0439', 'EKC28-K0141'])):
            page = self.client.get(self.url, {'tab': 'items', 'q': word})
            self.assertEqual([item.part_no for item in page.context['items']], found, word)
        page = self.client.get(self.url, {'tab': 'items', 'q': 'NOPE'})
        self.assertContains(page, '(으)로 찾은 품목이 없습니다')
        self.assertContains(page, '0 / 2')                                   # 찾은 수 / 전체 수
        self.assertNotContains(page, '{#')

    def test_overseas_tab_finds_by_part_or_order_number_and_counts_follow(self):
        self.assertEqual(overseas_status()['total'], 3)
        found = overseas_status(word='5161-0439')                            # 진영 품번으로
        self.assertEqual([(line['order'].order_no, line['order'].customer_part_no) for line in found['lines']],
                         [('4501320200', 'RKC74-K0028')])
        self.assertEqual((found['total'], found['registered'], found['counts']['open'], found['order_qty']),
                         (1, 3, 1, 8000))
        self.assertEqual(overseas_status(word='4501320201')['total'], 1)     # 수주번호로
        self.assertEqual(overseas_status(word='ekc28')['total'], 2)          # 고객 품번, 대소문자 구분 없음
        self.assertEqual(overseas_status('done', 'ekc28')['lines'], [])      # 상태와 함께
        page = self.client.get(self.url, {'tab': 'overseas', 'q': 'ekc28'})
        self.assertContains(page, 'id="csTabSearch"')
        self.assertContains(page, '전체 2')
        self.assertContains(page, '?tab=overseas&state=open&q=ekc28')        # 상태 단추를 눌러도 찾는 글자가 남는다
        page = self.client.get(self.url, {'tab': 'overseas', 'q': 'NOPE'})
        self.assertContains(page, '(으)로 찾은 수주가 없습니다')
        self.assertNotContains(page, '{#')
