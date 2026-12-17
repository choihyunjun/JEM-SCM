"""[성형 가동률 조회] 품번별 생산 탭과 품목별 점유율: 어떤 품번을 어느 호기에서 몇 개 만들었나."""
import json
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from orders.models import Part
from .models import MoldingDailyRecord, MoldingMachine, MoldingMaster, MoldingProductDetail
from .molding_parts import build_part_production, build_share


class MoldingPartProductionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('staff', password='x')
        self.user.profile.role, self.user.profile.account_type = 'STAFF', 'INTERNAL'
        self.user.profile.can_portal_molding = True
        self.user.profile.save()
        self.client.force_login(self.user)
        self.m1 = MoldingMachine.objects.create(code='M101', tonnage=110)
        self.m2 = MoldingMachine.objects.create(code='M201', tonnage=250)
        MoldingMaster.objects.create(part_no='P-A', part_name='하우징', material_type='A', machine=self.m1)
        self.made(self.m1, date(2026, 12, 1), '주간', [('P-A', '하우징', 900, 100)])
        self.made(self.m1, date(2026, 12, 1), '야간', [('P-A', '하우징', 500, 0), ('P-B', '커버', 300, 0)])
        self.made(self.m2, date(2026, 12, 2), '주간', [('P-A', '하우징', 200, 0)])       # 마스터의 생산호기가 아닌 호기
        self.made(self.m2, date(2026, 12, 20), '주간', [('P-B', '커버', 700, 50)])
        self.made(self.m2, date(2026, 11, 30), '주간', [('P-A', '하우징', 9999, 0)])     # 다른 달

    def made(self, machine, day, shift, items, text=''):
        record = MoldingDailyRecord.objects.create(machine=machine, date=day, shift=shift, status='가동', product_part_no=text)
        for part, name, good, bad in items:
            MoldingProductDetail.objects.create(record=record, item_cd=part, item_nm=name, good_qty=good, bad_qty=bad)
        return record

    def test_parts_show_which_machines_made_them_and_how_many(self):
        data = build_part_production(date(2026, 12, 1), date(2026, 12, 31))
        self.assertEqual([p['part'] for p in data['parts']], ['P-A', 'P-B'])            # 많이 만든 순
        a = data['parts'][0]
        self.assertEqual((a['name'], a['good'], a['bad'], a['total'], a['days']), ('하우징', 1600, 100, 1700, 2))
        self.assertEqual(a['rate'], 5.88)
        self.assertEqual([(m['code'], m['ton'], m['total'], m['days'], m['off_master']) for m in a['machines']],
                         [('M101', 110, 1500, 1, False), ('M201', 250, 200, 1, True)])
        self.assertEqual(a['master'], ['M101'])
        self.assertEqual(a['daily'][0], {'date': '2026-12-01', 'shift': '야간', 'code': 'M101', 'ton': 110, 'good': 500, 'bad': 0})
        self.assertEqual(len(a['daily']), 3)
        b = data['parts'][1]
        self.assertFalse(any(m['off_master'] for m in b['machines']))                   # 마스터에 호기가 없는 품번은 표시하지 않는다
        self.assertEqual(data['total'], {'good': 2600, 'bad': 150, 'total': 2750, 'rate': 5.45, 'days': 3})

        m2 = next(m for m in data['machines'] if m['code'] == 'M201')
        self.assertEqual((m2['ton'], m2['total'], m2['days']), (250, 950, 2))
        self.assertEqual([(p['part'], p['total'], p['off_master']) for p in m2['parts']], [('P-B', 750, False), ('P-A', 200, True)])

    def test_period_can_be_cut_to_days(self):
        data = build_part_production(date(2026, 12, 1), date(2026, 12, 1))
        self.assertEqual([(p['part'], p['total']) for p in data['parts']], [('P-A', 1500), ('P-B', 300)])
        self.assertEqual([m['code'] for m in data['machines']], ['M101'])
        across = build_part_production(date(2026, 11, 30), date(2026, 12, 2))            # 달을 넘겨도 된다
        self.assertEqual(across['parts'][0]['total'], 9999 + 1700)

    def test_old_records_without_item_rows_are_read_from_the_text(self):
        self.made(self.m1, date(2026, 12, 5), '주간', [], text='P-OLD: 1,200, P-A: 300')
        data = build_part_production(date(2026, 12, 5), date(2026, 12, 5))
        self.assertEqual({p['part']: (p['good'], p['bad']) for p in data['parts']}, {'P-OLD': (1200, 0), 'P-A': (300, 0)})

    def test_share_groups_small_items_into_others(self):
        Part.objects.create(part_no='P-A', part_name='하우징', part_group='HOUSING')
        share = build_share(date(2026, 12, 1), date(2026, 12, 31))
        self.assertEqual(share['part'], [{'label': 'P-A', 'qty': 1700}, {'label': 'P-B', 'qty': 1050}])
        self.assertEqual(share['group'], [{'label': 'HOUSING', 'qty': 1700}, {'label': '미분류', 'qty': 1050}])
        record = self.made(self.m1, date(2026, 12, 9), '주간', [(f'S-{i:02d}', '', 10 + i, 0) for i in range(12)])
        share = build_share(date(2026, 12, 9), date(2026, 12, 9))
        self.assertEqual(len(share['part']), 10)                                         # 9개 + 기타
        self.assertEqual(share['part'][-1], {'label': '기타 (3종)', 'qty': 10 + 11 + 12})
        self.assertEqual(sum(item['qty'] for item in share['part']), sum(10 + i for i in range(12)))
        self.assertEqual(record.product_details.count(), 12)

    def test_screen_and_data_address(self):
        page = self.client.get(reverse('material:molding_analytics'), {'year': 2026, 'month': 12})
        self.assertEqual(page.status_code, 200)
        for part in ('id="tabParts"', 'id="chartShare"', 'value="2026-12-01"', 'value="2026-12-31"'):
            self.assertContains(page, part)
        self.assertEqual(json.loads(page.context['part_share_data'])['part'][0], {'label': 'P-A', 'qty': 1700})
        for part in ('id="tabCharts"', 'id="tabTables"', 'id="tabMachine"', 'id="chartRanking"'):   # 기존 탭과 그래프는 그대로
            self.assertContains(page, part)

        url = reverse('material:molding_part_production')
        data = self.client.get(url, {'from': '2026-12-01', 'to': '2026-12-02'}).json()
        self.assertEqual((data['from'], data['to'], data['parts'][0]['total']), ('2026-12-01', '2026-12-02', 1700))
        self.assertEqual(self.client.get(url, {'from': '2026-12-02', 'to': '2026-12-01'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'from': '2025-01-01', 'to': '2026-12-01'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'from': '', 'to': 'x'}).status_code, 400)
        self.client.logout()
        self.assertEqual(self.client.get(url, {'from': '2026-12-01', 'to': '2026-12-02'}).status_code, 302)
