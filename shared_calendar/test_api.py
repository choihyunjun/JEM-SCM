"""GLOW 공유캘린더 접속 창구: 로그인, 구성원만 보기, 함께 고치기, 겹쳐 고치기 막기."""
import json

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase

from orders.models import UserProfile

from .models import GlowToken, SharedCalendar, SharedEvent


def person(username, account_type='INTERNAL', name=''):
    user = User.objects.create_user(username, password='pw-' + username)
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.account_type, profile.display_name, profile.department = account_type, name or username, '생산관리'
    profile.save()
    return user


class SharedCalendarApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.kim, self.lee, self.park = person('kim', name='김대리'), person('lee', name='이과장'), person('park', name='박사원')
        self.vendor = person('vendor', 'VENDOR', '협력사')
        self.tokens = {}

    def call(self, who, method, path, data=None):
        headers = {}
        if who:
            if who not in self.tokens:
                self.tokens[who] = self.post_login(who).json()['token']
            headers['HTTP_AUTHORIZATION'] = 'Bearer ' + self.tokens[who]
        url = '/glow/api/' + path
        if method == 'GET':
            return self.client.get(url, data or {}, **headers)
        return self.client.post(url, json.dumps(data or {}), content_type='application/json', **headers)

    def post_login(self, username, password=None):
        return self.client.post('/glow/api/login/', json.dumps({'username': username, 'password': password or 'pw-' + username, 'device': '시험 PC'}),
                                content_type='application/json')

    def make_calendar(self, who='kim', members=None, name='생산관리팀'):
        response = self.call(who, 'POST', 'calendars/', {'name': name, 'color': '#3B82F6', 'members': members if members is not None else [self.lee.id]})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['calendar']

    def state(self, who, start='2026-12-01', end='2026-12-31'):
        response = self.call(who, 'GET', 'state/', {'from': start, 'to': end})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    # ---- 로그인
    def test_login_gives_a_token_and_keeps_only_its_fingerprint(self):
        response = self.post_login('kim')
        self.assertEqual(response.status_code, 200)
        token = response.json()['token']
        self.assertEqual(response.json()['user']['name'], '김대리')
        stored = GlowToken.objects.get(user=self.kim)
        self.assertNotEqual(stored.key_hash, token)
        self.assertEqual(stored.device, '시험 PC')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_vendor_account_cannot_log_in(self):
        self.assertEqual(self.post_login('vendor').status_code, 403)
        self.assertFalse(GlowToken.objects.exists())

    def test_wrong_password_is_refused_and_five_misses_lock_the_door(self):
        for _ in range(5):
            self.assertEqual(self.post_login('kim', 'nope').status_code, 401)
        self.assertEqual(self.post_login('kim').status_code, 429)      # 맞는 비밀번호도 10분 동안은 안 받는다

    def test_no_token_or_a_made_up_token_is_refused(self):
        self.assertEqual(self.client.get('/glow/api/state/', {'from': '2026-12-01', 'to': '2026-12-31'}).status_code, 401)
        self.assertEqual(self.client.get('/glow/api/state/', HTTP_AUTHORIZATION='Bearer ' + 'x' * 43).status_code, 401)

    def test_a_session_login_alone_does_not_open_it(self):
        self.client.force_login(self.kim)
        self.assertEqual(self.client.get('/glow/api/state/', {'from': '2026-12-01', 'to': '2026-12-31'}).status_code, 401)

    def test_logout_and_a_deactivated_account_end_the_token(self):
        self.state('kim')
        self.kim.is_active = False
        self.kim.save()
        self.assertEqual(self.call('kim', 'GET', 'state/', {'from': '2026-12-01', 'to': '2026-12-31'}).status_code, 401)
        self.state('lee')
        self.assertEqual(self.call('lee', 'POST', 'logout/').status_code, 200)
        self.assertEqual(self.call('lee', 'GET', 'state/', {'from': '2026-12-01', 'to': '2026-12-31'}).status_code, 401)

    # ---- 달력
    def test_calendar_is_seen_by_members_only(self):
        calendar = self.make_calendar()
        self.assertEqual([m['name'] for m in calendar['members']], ['김대리', '이과장'])     # 만든 사람은 늘 들어간다
        self.assertTrue(calendar['mine'])
        seen = self.state('lee')['calendars']
        self.assertEqual([(c['name'], c['mine'], c['owner']) for c in seen], [('생산관리팀', False, '김대리')])
        self.assertEqual(self.state('park')['calendars'], [])

    def test_vendor_cannot_be_made_a_member_and_is_not_listed(self):
        response = self.call('kim', 'POST', 'calendars/', {'name': '달력', 'color': '#3b82f6', 'members': [self.vendor.id]})
        self.assertEqual(response.status_code, 400)
        names = [p['name'] for p in self.call('kim', 'GET', 'people/').json()['people']]
        self.assertEqual(names, ['김대리', '박사원', '이과장'])

    def test_only_the_maker_changes_or_deletes_a_calendar(self):
        calendar = self.make_calendar()
        change = {'name': '바꾼 이름', 'color': '#ef4444', 'members': [self.lee.id, self.park.id]}
        self.assertEqual(self.call('lee', 'POST', f"calendars/{calendar['id']}/", change).status_code, 403)
        self.assertEqual(self.call('park', 'POST', f"calendars/{calendar['id']}/", change).status_code, 404)
        self.assertEqual(self.call('kim', 'POST', f"calendars/{calendar['id']}/", change).status_code, 200)
        self.assertEqual(self.state('park')['calendars'][0]['name'], '바꾼 이름')
        self.assertEqual(self.call('lee', 'POST', f"calendars/{calendar['id']}/delete/").status_code, 403)
        self.assertEqual(self.call('kim', 'POST', f"calendars/{calendar['id']}/delete/").status_code, 200)
        self.assertEqual(self.state('lee')['calendars'], [])
        self.assertTrue(SharedCalendar.objects.filter(pk=calendar['id'], deleted_at__isnull=False).exists())   # 자료는 남는다

    def test_member_can_leave_but_the_maker_cannot(self):
        calendar = self.make_calendar()
        self.assertEqual(self.call('kim', 'POST', f"calendars/{calendar['id']}/leave/").status_code, 403)
        self.assertEqual(self.call('lee', 'POST', f"calendars/{calendar['id']}/leave/").status_code, 200)
        self.assertEqual(self.state('lee')['calendars'], [])

    def test_bad_calendar_values_are_refused(self):
        for bad in ({'name': '', 'color': '#3b82f6', 'members': []}, {'name': '달력', 'color': 'red', 'members': []},
                    {'name': '달력', 'color': '#3b82f6', 'members': 'kim'}, {'name': 'x' * 61, 'color': '#3b82f6', 'members': []}):
            self.assertEqual(self.call('kim', 'POST', 'calendars/', bad).status_code, 400, bad)

    # ---- 일정
    def event(self, calendar, **extra):
        return {'calendar': calendar['id'], 'title': '고객 감사', 'start': '2026-12-10', 'end': '2026-12-11', 'startTime': '', 'endTime': '', 'memo': '', **extra}

    def test_every_member_adds_changes_and_deletes_events(self):
        calendar = self.make_calendar()
        made = self.call('lee', 'POST', 'events/', self.event(calendar)).json()['event']
        self.assertEqual((made['revision'], made['updatedBy']), (1, '이과장'))
        changed = self.call('kim', 'POST', f"events/{made['id']}/", self.event(calendar, title='고객 감사(변경)', startTime='09:00', endTime='10:30', revision=1))
        self.assertEqual(changed.status_code, 200, changed.content)
        seen = self.state('lee')['events']
        self.assertEqual([(e['title'], e['startTime'], e['endTime'], e['revision'], e['updatedBy']) for e in seen],
                         [('고객 감사(변경)', '09:00', '10:30', 2, '김대리')])
        self.assertEqual(self.call('lee', 'POST', f"events/{made['id']}/delete/", {'revision': 2}).status_code, 200)
        self.assertEqual(self.state('kim')['events'], [])
        self.assertTrue(SharedEvent.objects.filter(pk=made['id'], deleted_at__isnull=False).exists())

    def test_two_people_changing_the_same_event_the_second_is_told(self):
        calendar = self.make_calendar()
        made = self.call('kim', 'POST', 'events/', self.event(calendar)).json()['event']
        self.assertEqual(self.call('lee', 'POST', f"events/{made['id']}/", self.event(calendar, title='이과장이 고침', revision=1)).status_code, 200)
        late = self.call('kim', 'POST', f"events/{made['id']}/", self.event(calendar, title='김대리가 늦게 고침', revision=1))
        self.assertEqual(late.status_code, 409)
        self.assertIn('이과장님이 먼저 고쳤습니다', late.json()['error'])
        self.assertEqual(late.json()['event']['title'], '이과장이 고침')
        self.assertEqual(self.call('kim', 'POST', f"events/{made['id']}/delete/", {'revision': 1}).status_code, 409)
        self.assertEqual(SharedEvent.objects.get(pk=made['id']).title, '이과장이 고침')

    def test_outsider_cannot_see_add_change_or_delete(self):
        calendar = self.make_calendar()
        made = self.call('kim', 'POST', 'events/', self.event(calendar)).json()['event']
        self.assertEqual(self.state('park')['events'], [])
        self.assertEqual(self.call('park', 'POST', 'events/', self.event(calendar)).status_code, 404)
        self.assertEqual(self.call('park', 'POST', f"events/{made['id']}/", self.event(calendar, revision=1)).status_code, 404)
        self.assertEqual(self.call('park', 'POST', f"events/{made['id']}/delete/", {'revision': 1}).status_code, 404)
        other = self.make_calendar('park', [], '박사원 달력')
        self.assertEqual(self.call('park', 'POST', f"events/{made['id']}/", self.event(other, revision=1)).status_code, 404)   # 남의 일정을 내 달력으로 못 가져온다
        self.assertEqual(self.call('kim', 'POST', f"events/{made['id']}/", self.event(other, revision=1)).status_code, 404)    # 내가 못 보는 달력으로 못 옮긴다

    def test_only_events_touching_the_asked_period_come_back(self):
        calendar = self.make_calendar()
        for title, start, end in (('11월', '2026-11-20', '2026-11-25'), ('걸침', '2026-11-28', '2026-12-02'), ('12월', '2026-12-15', '2026-12-15'), ('1월', '2027-01-03', '2027-01-03')):
            self.assertEqual(self.call('kim', 'POST', 'events/', self.event(calendar, title=title, start=start, end=end)).status_code, 200)
        self.assertEqual([e['title'] for e in self.state('kim')['events']], ['걸침', '12월'])
        self.assertEqual(self.call('kim', 'GET', 'state/', {'from': '2026-01-01', 'to': '2028-01-01'}).status_code, 400)

    def test_event_status_is_kept_when_an_older_glow_leaves_it_out(self):
        calendar = self.make_calendar()
        made = self.call('lee', 'POST', 'events/', self.event(calendar)).json()['event']
        self.assertEqual(made['status'], 'todo')
        done = self.call('kim', 'POST', f"events/{made['id']}/", self.event(calendar, status='done', revision=1)).json()['event']
        self.assertEqual((done['status'], done['revision']), ('done', 2))
        # 상태를 모르는 예전 GLOW가 제목만 고쳐도 완료 표시는 남는다.
        again = self.call('lee', 'POST', f"events/{made['id']}/", self.event(calendar, title='고객 감사(시간 변경)', revision=2)).json()['event']
        self.assertEqual((again['status'], again['title']), ('done', '고객 감사(시간 변경)'))
        self.assertEqual(self.state('kim')['events'][0]['status'], 'done')
        self.assertEqual(self.call('kim', 'POST', f"events/{made['id']}/", self.event(calendar, status='끝', revision=3)).status_code, 400)
        self.assertEqual(self.call('kim', 'POST', 'events/', self.event(calendar, status='doing')).json()['event']['status'], 'doing')

    def test_each_event_names_who_first_put_it_in(self):
        calendar = self.make_calendar()
        made = self.call('lee', 'POST', 'events/', self.event(calendar)).json()['event']
        self.assertEqual((made['createdById'], made['createdBy']), (self.lee.id, '이과장'))
        self.call('kim', 'POST', f"events/{made['id']}/", self.event(calendar, title='고객 감사(변경)', revision=1))
        seen = self.state('kim')['events'][0]
        # 다른 사람이 고쳐도 처음 넣은 사람은 그대로이고, 마지막에 고친 사람은 따로 나온다.
        self.assertEqual((seen['createdById'], seen['createdBy'], seen['updatedBy']), (self.lee.id, '이과장', '김대리'))

    def test_bad_event_values_are_refused(self):
        calendar = self.make_calendar()
        for bad in ({'title': ''}, {'start': '2026-12-12', 'end': '2026-12-11'}, {'start': '12/10'}, {'endTime': '10:00'},
                    {'start': '2026-12-10', 'end': '2026-12-10', 'startTime': '10:00', 'endTime': '09:00'}, {'startTime': '25:00'}, {'memo': 'x' * 4001}):
            self.assertEqual(self.call('kim', 'POST', 'events/', self.event(calendar, **bad)).status_code, 400, bad)
        self.assertFalse(SharedEvent.objects.exists())

    # ---- SCM 화면에는 나오지 않는다
    def test_nothing_of_it_is_shown_in_scm(self):
        from django.contrib import admin
        registered = {model.__name__ for model in admin.site._registry}
        self.assertFalse({'GlowToken', 'SharedCalendar', 'SharedEvent'} & registered)
        self.assertEqual(self.client.get('/glow/').status_code, 404)             # 화면 주소가 없다
        self.assertEqual(self.client.get('/glow/api/state/').status_code, 401)   # 창구는 JSON으로만 답한다
