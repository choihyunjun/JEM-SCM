from datetime import datetime, time, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from orders.models import Notice, UserProfile
from shared_calendar.models import SharedCalendar, SharedEvent

from . import portal_home
from .models import Meeting, MeetingTopic, MeetingTopicStep, PortalNotice


def person(username, display_name='', account_type='INTERNAL'):
    user = User.objects.create_user(username, password='x')
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.account_type, profile.role, profile.display_name = account_type, 'STAFF', display_name
    profile.save()
    return User.objects.get(pk=user.pk)               # 만들 때 붙은 옛 권한 사본을 버리고 다시 읽는다


class PortalHomeTests(TestCase):
    """업무포털 메인(사내 게시판형): 공지사항, 이번 주 일정, 내 후속업무, 최근 회의록."""

    def setUp(self):
        self.today = timezone.localdate()
        self.kim = person('kim', '김민재')
        self.lee = person('lee', '이영희')

    def at(self, days, hour=10):
        return timezone.make_aware(datetime.combine(self.today + timedelta(days=days), time(hour, 0)))

    def test_week_has_my_meetings_and_my_calendars_only(self):
        mine = Meeting.objects.create(title='주간 회의', meeting_at=self.at(0, 15), author=self.kim)
        invited = Meeting.objects.create(title='초대받은 회의', meeting_at=self.at(2), author=self.lee)
        invited.attendees.add(self.kim)
        Meeting.objects.create(title='남의 회의', meeting_at=self.at(1), author=self.lee)
        Meeting.objects.create(title='다음 달 회의', meeting_at=self.at(9), author=self.kim)
        team = SharedCalendar.objects.create(name='생산기획팀', owner=self.lee)
        team.members.add(self.kim)
        other = SharedCalendar.objects.create(name='남의 캘린더', owner=self.lee)
        tomorrow = self.today + timedelta(days=1)
        SharedEvent.objects.create(calendar=team, title='출장', start_date=tomorrow, end_date=tomorrow)
        SharedEvent.objects.create(calendar=team, title='지운 일정', start_date=self.today, end_date=self.today, deleted_at=timezone.now())
        SharedEvent.objects.create(calendar=other, title='남의 일정', start_date=self.today, end_date=self.today)
        week = portal_home.build(self.kim, self.today)['week']
        self.assertEqual([(row['day'], row['time'], row['title'], row['kind']) for row in week[:2]],
                         [('오늘', '15:00', '주간 회의', '회의'), ('내일', '종일', '출장', '생산기획팀')])
        self.assertEqual([row['title'] for row in week], ['주간 회의', '출장', '초대받은 회의'])
        self.assertEqual(week[0]['url'], reverse('material:meeting_detail', args=[mine.pk]))

    def test_follow_ups_with_my_name_from_my_meetings(self):
        meeting = Meeting.objects.create(title='경영점검회의', meeting_at=self.at(-3), author=self.kim, status='DONE')
        topic = MeetingTopic.objects.create(meeting=meeting, title='불량 대책', status='DOING')
        MeetingTopicStep.objects.create(topic=topic, text='대책서 작성', due_date=self.today - timedelta(days=2), owner='김민재 선임')
        MeetingTopicStep.objects.create(topic=topic, text='견적 비교', due_date=self.today + timedelta(days=1), owner='김민재, 이영희')
        MeetingTopicStep.objects.create(topic=topic, text='남의 일', owner='이영희')
        done = MeetingTopic.objects.create(meeting=meeting, title='끝난 안건', status='DONE')
        MeetingTopicStep.objects.create(topic=done, text='끝난 일', owner='김민재')
        secret = Meeting.objects.create(title='내가 없는 회의', meeting_at=self.at(-1), author=self.lee)
        MeetingTopicStep.objects.create(topic=MeetingTopic.objects.create(meeting=secret, title='비공개'), text='못 보는 일', owner='김민재')
        steps = portal_home.build(self.kim, self.today)['steps']
        self.assertEqual([(row['text'], row['left'], row['late']) for row in steps], [('대책서 작성', -2, 2), ('견적 비교', 1, 0)])

    def test_recent_minutes_are_finished_meetings_i_was_in(self):
        Meeting.objects.create(title='소집만 한 회의', meeting_at=self.at(1), author=self.kim)
        Meeting.objects.create(title='끝난 회의', meeting_at=self.at(-2), author=self.kim, status='DONE')
        Meeting.objects.create(title='종결한 회의', meeting_at=self.at(-5), author=self.kim, status='CLOSED')
        Meeting.objects.create(title='남의 회의록', meeting_at=self.at(-1), author=self.lee, status='DONE')
        minutes = portal_home.build(self.kim, self.today)['minutes']
        self.assertEqual([(row['title'], row['closed']) for row in minutes], [('끝난 회의', False), ('종결한 회의', True)])

    def test_staff_post_notices_and_only_the_writer_or_admin_changes_them(self):
        self.client.force_login(self.kim)
        self.client.post(reverse('material:portal_notice_save'), {'title': '연말 재고조사 안내', 'content': '12/29', 'is_important': 'on'})
        notice = PortalNotice.objects.get()
        self.assertEqual((notice.created_by, notice.is_important), (self.kim, True))
        page = self.client.get(reverse('material:production_main'))
        self.assertContains(page, '연말 재고조사 안내')
        self.assertTrue(page.context['home']['notices'][0]['can_edit'])
        self.client.force_login(self.lee)
        self.assertEqual(self.client.post(reverse('material:portal_notice_edit', args=[notice.pk]), {'title': '바꿈'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('material:portal_notice_delete', args=[notice.pk])).status_code, 403)
        self.assertFalse(self.client.get(reverse('material:production_main')).context['home']['notices'][0]['can_edit'])
        self.client.force_login(User.objects.create_superuser('boss', password='x'))
        self.client.post(reverse('material:portal_notice_edit', args=[notice.pk]), {'title': '연말 재고조사 일정'})
        notice.refresh_from_db()
        self.assertEqual((notice.title, notice.is_important), ('연말 재고조사 일정', False))
        self.client.post(reverse('material:portal_notice_delete', args=[notice.pk]))
        self.assertFalse(PortalNotice.objects.exists())

    def test_vendor_notices_stay_out_and_vendors_cannot_post(self):
        Notice.objects.create(title='협력사 공지', content='-')            # SCM 공지는 협력사용이라 섞지 않는다
        self.client.force_login(self.kim)
        page = self.client.get(reverse('material:production_main'))
        self.assertNotContains(page, '협력사 공지')
        self.assertContains(page, '등록된 공지사항이 없습니다')
        self.client.force_login(person('vendor', account_type='VENDOR'))
        self.assertEqual(self.client.post(reverse('material:portal_notice_save'), {'title': '스팸'}).status_code, 403)
        self.assertFalse(PortalNotice.objects.exists())

    def test_one_failing_box_does_not_break_the_page(self):
        PortalNotice.objects.create(title='공지', created_by=self.kim)
        with mock.patch.object(portal_home, '_week', side_effect=RuntimeError('boom')), self.assertLogs('material.portal_home', level='ERROR'):
            home = portal_home.build(self.kim, self.today)
        self.assertEqual(len(home['notices']), 1)
