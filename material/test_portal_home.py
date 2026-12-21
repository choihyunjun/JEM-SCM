from datetime import datetime, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from orders.models import UserProfile

from . import portal_home
from .models import Meeting


def person(username, **permissions):
    user = User.objects.create_user(username, password='x')
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.account_type, profile.role = 'INTERNAL', 'STAFF'
    for name, value in permissions.items():
        setattr(profile, name, value)
    profile.save()
    return User.objects.get(pk=user.pk)               # 만들 때 붙은 옛 권한 사본을 버리고 다시 읽는다


class PortalHomeTests(TestCase):
    """업무포털 메인: 오늘 확인할 일은 건수가 있는 것만, 팀 묶음은 권한이 있는 팀만."""

    def setUp(self):
        self.today = timezone.localdate()
        self.noon = timezone.make_aware(datetime(self.today.year, self.today.month, self.today.day, 12, 0))

    def test_people_see_only_their_teams_and_their_meetings(self):
        kim = person('kim', can_portal_mold=True)
        lee = person('lee')
        mine = Meeting.objects.create(title='오늘 주간 회의', meeting_at=self.noon, author=kim)
        later = Meeting.objects.create(title='모레 회의', meeting_at=self.noon + timedelta(days=2), author=lee)
        later.attendees.add(kim)
        Meeting.objects.create(title='남의 회의', meeting_at=self.noon, author=lee)
        Meeting.objects.create(title='끝난 회의', meeting_at=self.noon, author=kim, status='DONE')
        home = portal_home.build(kim, self.today, mt_need=2, mold_total=30)
        self.assertEqual([team['name'] for team in home['teams']], ['회의실', '금형팀'])          # 권한 없는 팀은 없다
        self.assertEqual([(item['what'], item['note'], item['count']) for item in home['todo']],
                         [('오늘 12:00 회의', '오늘 주간 회의', ''), ('MT 주기가 된 금형', '', '2')])
        self.assertEqual(home['todo'][0]['url'], reverse('material:meeting_detail', args=[mine.pk]))
        rooms = home['teams'][0]['figures']
        self.assertEqual([(f['label'], f['value'], f['sub']) for f in rooms], [('오늘 회의', '1', '7일 안 예정 2건')])
        mold = home['teams'][1]['figures'][0]
        self.assertEqual((mold['value'], mold['state'], mold['sub']), ('2', 'bad', '등록 금형 30개'))

    def test_nothing_to_check_is_said_plainly_and_the_page_has_no_faq(self):
        self.client.force_login(person('park'))
        page = self.client.get(reverse('material:production_main'))
        self.assertEqual(page.context['home']['todo'], [])
        self.assertContains(page, '오늘 확인할 일이 없습니다')
        self.assertNotContains(page, '자주 묻는 질문')

    def test_every_team_shows_for_an_administrator_with_coloured_figures(self):
        boss = User.objects.create_superuser('boss', password='x')
        home = portal_home.build(boss, self.today, molding_util=91.2, molding_running=3, molding_machines=10, mt_need=0)
        self.assertEqual([team['name'] for team in home['teams']], ['회의실', '생산기획팀', '성형팀', '금형팀', '현장공통', '경영관리'])
        self.assertEqual(home['todo'], [])                                                     # 건수가 없으면 올리지 않는다
        molding = home['teams'][2]['figures']
        self.assertEqual([(f['value'], f['unit'], f['state']) for f in molding], [('91.2', '%', 'good'), ('3', '대', '')])
        self.client.force_login(boss)
        page = self.client.get(reverse('material:production_main')).content.decode()
        for link in ('material:resin_order', 'material:customer_shipping', 'material:meeting_list', 'material:budget',
                     'material:molding_utilization', 'material:mold_mt_dashboard', 'material:process_tag_form'):
            self.assertIn(reverse(link), page)
        self.assertIn('class="team t-molding"', page)

    def test_one_failing_team_does_not_break_the_page(self):
        boss = User.objects.create_superuser('boss2', password='x')
        with mock.patch('material.resin_order.build_order_report', side_effect=RuntimeError('boom')), self.assertLogs('material.portal_home', level='ERROR'):
            home = portal_home.build(boss, self.today)
        self.assertNotIn('생산기획팀', [team['name'] for team in home['teams']])
        self.assertIn('금형팀', [team['name'] for team in home['teams']])
