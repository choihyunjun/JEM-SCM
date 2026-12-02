"""첫 화면 속도 수정(2026-12-02): 숫자는 그대로이고 조회 방식만 바뀌었는지 확인한다.

- WMS 현황판: 날짜 조건을 `date__date`(기록마다 변환)에서 범위 비교로 바꿨다
- 생산현장 첫 화면: MT 주기 설정을 금형마다 읽지 않고 한 번만 읽는다
"""
from datetime import datetime, time, timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from orders.models import Part
from .models import MaterialTransaction, MoldMaster, MoldMTSetting, MoldShotRecord, Warehouse

IN_TYPES = ['IN_SCM', 'IN_MANUAL', 'IN_ERP', 'RCV_ERP']
OUT_TYPES = ['OUT_PROD', 'OUT_RETURN', 'OUT_MANUAL', 'OUT_ERP', 'ISU_ERP']


class DashboardDateRangeTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username='speed', is_superuser=True))
        self.part = Part.objects.create(part_no='SP-1', part_name='speed')
        self.wh = Warehouse.objects.create(code='2000', name='Store')
        self.today = timezone.now().date()                      # 현황판이 쓰는 '오늘'
        start = timezone.make_aware(datetime.combine(self.today, time.min))
        month = timezone.make_aware(datetime.combine(self.today.replace(day=1), time.min))
        moments = [start, start + timedelta(hours=23, minutes=59, seconds=59),            # 오늘의 처음과 끝
                   start - timedelta(seconds=1), start + timedelta(days=1),              # 바로 전날, 바로 다음 날
                   month, month - timedelta(seconds=1), start - timedelta(days=6), start - timedelta(days=8)]
        for i, at in enumerate(moments):
            for kind in ('IN_MANUAL', 'OUT_PROD', 'TRANSFER'):
                MaterialTransaction.objects.create(transaction_no=f'{kind}-{i}', transaction_type=kind, part=self.part,
                                                   quantity=10 + i, warehouse_to=self.wh, date=at)

    def expected(self):
        """고치기 전 방식(date__date)으로 센 값."""
        rows = MaterialTransaction.objects
        return {
            'today_in_count': rows.filter(date__date=self.today, transaction_type__in=IN_TYPES).count(),
            'today_out_count': rows.filter(date__date=self.today, transaction_type__in=OUT_TYPES).count(),
            'month_in_count': rows.filter(date__date__gte=self.today.replace(day=1), transaction_type__in=IN_TYPES).count(),
            'month_out_count': rows.filter(date__date__gte=self.today.replace(day=1), transaction_type__in=OUT_TYPES).count(),
        }

    def test_page_counts_match_the_old_date_comparison_at_the_day_and_month_edges(self):
        expected = self.expected()
        self.assertEqual(expected['today_in_count'], 2)          # 오늘의 처음과 끝 두 건만 (경계가 제대로 걸리는지)
        context = self.client.get(reverse('material:dashboard')).context
        self.assertEqual({key: context[key] for key in expected}, expected)
        self.assertEqual(len(context['recent_inbound']), expected['today_in_count'])
        self.assertEqual(len(context['recent_outbound']), expected['today_out_count'])

    def test_polling_api_gives_the_same_numbers(self):
        expected = self.expected()
        data = self.client.get(reverse('material:dashboard_api')).json()
        self.assertEqual({key: data[key] for key in ('today_in_count', 'today_out_count')},
                         {key: expected[key] for key in ('today_in_count', 'today_out_count')})

    def test_no_per_row_date_conversion_is_left_on_the_transaction_table(self):
        with CaptureQueriesContext(connection) as queries:
            self.client.get(reverse('material:dashboard'))
            self.client.get(reverse('material:dashboard_api'))
        slow = [q['sql'] for q in queries if 'material_materialtransaction' in q['sql'] and 'django_datetime_cast_date' in q['sql']]
        self.assertEqual(slow, [])


class ProductionMainMtTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create(username='mold', is_superuser=True))
        MoldMTSetting.objects.create(material_type='A', grade_a=1000)      # 등급 A의 주기를 설정으로 지정
        specs = [('A', 1200, 0), ('A', 900, 0), ('B', 31000, 0), ('B', 29000, 0), ('', 30000, 0), ('', 100, 0),
                 ('C', 45000, 10000), ('A', 5000, 4500)]
        for i, (grade, shots, last_mt) in enumerate(specs):
            mold = MoldMaster.objects.create(mold_name=f'M{i}', part_no=f'P{i}', grade=grade, total_shots_prev=shots - 100,
                                             last_mt_shots=last_mt)
            MoldShotRecord.objects.create(mold=mold, year=2026, month=11, shots=100)
        MoldMaster.objects.create(mold_name='inactive', part_no='PX', grade='A', total_shots_prev=99999, is_active=False)

    def by_property(self):
        """고치기 전 방식: 금형마다 MoldMaster.mt_interval을 읽는다."""
        return sum(1 for m in MoldMaster.objects.filter(is_active=True)
                   if m.mt_interval > 0 and m.shots_since_last_mt >= m.mt_interval)

    def test_count_matches_the_per_mold_property(self):
        expected = self.by_property()
        self.assertEqual(expected, 4)        # A 1200(설정 1000), B 31000, 등급 없음 30000, C 35000(기본 30000)
        self.assertEqual(self.client.get(reverse('material:production_main')).context['mt_need'], expected)

    def test_settings_are_read_once_however_many_molds_there_are(self):
        def setting_queries():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(reverse('material:production_main'))
            return sum('material_moldmtsetting' in q['sql'] for q in queries)
        self.assertEqual(setting_queries(), 1)
        for i in range(40):
            MoldMaster.objects.create(mold_name=f'more{i}', part_no=f'Q{i}', grade='A', total_shots_prev=5000)
        self.assertEqual(setting_queries(), 1)
