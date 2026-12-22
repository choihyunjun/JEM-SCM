"""[업무포털] 회의: 소집 → 의견 → 회의록 → 인쇄, 소집 메일, 글 서식 걸러내기, 내부 직원 전용."""
import json
import os
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from orders.models import UserProfile
from . import meeting_files
from .meetings import clean_html
from .models import Meeting, MeetingComment, MeetingFile, MeetingImage, MeetingTopic

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 40


def person(username, kind='INTERNAL', email='', name='', **extra):
    user = User.objects.create_user(username, email=email, password='x', **extra)
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.account_type, profile.display_name = kind, name or username
    profile.save()
    return user


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', MEDIA_ROOT=tempfile.mkdtemp())
class MeetingTests(TestCase):
    def setUp(self):
        self.writer = person('writer', email='writer@example.com', name='김작성')
        self.kim = person('kim', email='kim@example.com', name='김참석')
        self.lee = person('lee', name='이참석')                     # 메일 주소 없음
        self.vendor = person('vendor', kind='VENDOR', email='v@example.com')
        self.client.force_login(self.writer)

    def save(self, pk=None, **over):
        data = {'title': '주간 생산 회의', 'meeting_at': '2026-12-20T10:00', 'place': '2층 회의실', 'status': 'PLANNED',
                'agenda': '1. 납기\n2. 불량', 'body': '', 'attendees': [self.kim.pk, self.lee.pk], 'other_attendees': ''}
        data.update(over)
        url = reverse('material:meeting_edit', args=[pk]) if pk else reverse('material:meeting_new')
        return self.client.post(url, data)

    def test_convene_then_comment_then_write_minutes(self):
        response = self.save()
        meeting = Meeting.objects.get()
        self.assertRedirects(response, reverse('material:meeting_detail', args=[meeting.pk]))
        self.assertEqual((meeting.author, meeting.status, meeting.place), (self.writer, 'PLANNED', '2층 회의실'))
        self.assertEqual(set(meeting.attendees.all()), {self.kim, self.lee, self.writer})   # 작성자는 자동으로 들어간다
        form = self.client.get(reverse('material:meeting_edit', args=[meeting.pk]))
        self.assertEqual(form.context['author_id'], self.writer.pk)
        self.assertIn('ErpSearchPick.attach(peopleInput', form.content.decode())         # 검색해서 추가하는 칸
        self.assertIn('tabStays: true', form.content.decode())                           # Tab으로 추가해도 커서는 검색 칸에 남는다
        for part in ('id="mtTopics"', 'id="mtKind"', 'mtDraftBar', 'id="mtMailInput"'):   # 안건 칸, 양식, 임시 저장 알림 줄, 메일 주소 칸
            self.assertIn(part, form.content.decode())
        for gone in ('id="mtDecisions"', 'id="mtTasks"', '기타 내용', 'id="mtArea"', 'id="mtPnl"', 'id="mtFollowups"', 'id="mtStatus"'):   # 회의록·손익·보고 안건·확정은 보기 화면에서
            self.assertNotIn(gone, form.content.decode())
        self.assertEqual([t['title'] for t in form.context['rows']['topics']], ['1. 납기', '2. 불량'])   # 예전에 적은 안건 글은 안건 칸으로 옮겨 보여 준다
        self.assertNotIn('type="checkbox"', form.content.decode())

        self.client.force_login(self.kim)                          # 참석자가 미리 의견을 단다
        self.client.post(reverse('material:meeting_comment', args=[meeting.pk]), {'text': '납기 자료 준비하겠습니다'})
        self.assertEqual(MeetingComment.objects.get().author, self.kim)
        page = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        self.assertIn('납기 자료 준비하겠습니다', page)
        self.assertNotIn('소집 메일 보내기', page)                   # 작성자가 아니면 고치기·메일 단추가 없다
        self.assertEqual(self.save(pk=meeting.pk, title='바꿈').status_code, 302)
        self.assertEqual(Meeting.objects.get().title, '주간 생산 회의')

        self.client.force_login(self.writer)                       # 회의 뒤 작성자가 회의 내용을 채운다
        self.save(pk=meeting.pk, body='<h2>결정</h2><p style="color: #ff0000">납기 <b>12/24</b></p>')
        self.client.post(reverse('material:meeting_close', args=[meeting.pk]))
        meeting.refresh_from_db()
        self.assertEqual(meeting.status, 'DONE')
        self.assertIn('<b>12/24</b>', meeting.body)
        listing = self.client.get(reverse('material:meeting_list')).content.decode()
        self.assertIn('주간 생산 회의', listing)
        self.assertIn('회의록 완료', listing)

    def test_title_is_required_and_what_was_typed_is_kept(self):
        response = self.save(title=' ', agenda='남아야 하는 안건')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Meeting.objects.exists())
        self.assertEqual(response.context['rows']['topics'], [{'id': None, 'title': '남아야 하는 안건', 'dept': '', 'source': ''}])

    def test_only_internal_staff_can_open_anything(self):
        self.save()
        meeting = Meeting.objects.get()
        self.client.force_login(self.vendor)
        for name, args in (('meeting_list', []), ('meeting_new', []), ('meeting_detail', [meeting.pk]),
                           ('meeting_print', [meeting.pk]), ('meeting_edit', [meeting.pk])):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(f'material:{name}', args=args)).status_code, 403)
        self.assertEqual(self.client.post(reverse('material:meeting_comment', args=[meeting.pk]), {'text': 'x'}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('material:meeting_list')).status_code, 302)

    def test_invite_mail_goes_to_attendees_with_an_address_and_is_logged(self):
        from admin_app.models import NotificationLog
        self.save()
        meeting = Meeting.objects.get()
        self.client.force_login(self.kim)                          # 작성자가 아니면 보낼 수 없다
        self.client.post(reverse('material:meeting_invite', args=[meeting.pk]))
        self.assertEqual(len(mail.outbox), 0)
        self.client.force_login(self.writer)
        response = self.client.post(reverse('material:meeting_invite', args=[meeting.pk]), follow=True)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ['kim@example.com', 'writer@example.com'])
        sent = mail.outbox[0]
        self.assertIn('주간 생산 회의', sent.subject)
        html = sent.alternatives[0][0]
        for line in ('1. 납기', '2. 불량', '안건 확인하고 의견 남기기', '12월 20일 (일) 10:00'):
            self.assertIn(line, html)
        meeting.refresh_from_db()
        self.assertTrue(len(meeting.guest_key) >= 40)                 # 메일의 링크는 이 회의만 여는 긴 열쇠가 든 주소다
        self.assertIn(reverse('material:meeting_guest', args=[meeting.guest_key]), html)
        self.assertNotIn('<div', html)                               # 아웃룩에서 깨지지 않게 표로만 짠다
        notes = ' '.join(str(m) for m in response.context['messages'])
        self.assertIn('김참석', notes)
        self.assertIn('메일 주소가 없어 보내지 못했습니다: 이참석', notes)
        meeting.refresh_from_db()
        self.assertIsNotNone(meeting.invited_at)
        log = NotificationLog.objects.get(recipient_email='kim@example.com')
        self.assertEqual((log.status, log.recipient_email, log.reference_id), ('SENT', 'kim@example.com', f'meeting:{meeting.pk}'))


    def test_typed_addresses_get_the_invite_too_and_bad_ones_are_refused(self):
        bad = self.save(extra_emails='hong@example.com, 주소아님')
        self.assertEqual(bad.status_code, 200)
        self.assertFalse(Meeting.objects.exists())
        self.assertIn('메일 주소를 확인해 주세요: 주소아님', bad.content.decode())
        self.save(extra_emails='hong@example.com; KIM@example.com\npark@example.com hong@example.com')
        meeting = Meeting.objects.get()
        self.assertEqual(meeting.extra_emails, 'hong@example.com, KIM@example.com, park@example.com')
        self.client.post(reverse('material:meeting_invite', args=[meeting.pk]))
        # 참석자 김참석(kim@example.com)과 겹치는 주소는 한 번만 보낸다
        self.assertEqual(sorted(m.to[0] for m in mail.outbox),
                         ['hong@example.com', 'kim@example.com', 'park@example.com', 'writer@example.com'])
        page = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        self.assertIn('메일 주소가 있는 4명에게', page)
        self.assertIn('hong@example.com', page)

    def test_body_keeps_formatting_but_drops_anything_that_could_run(self):
        dirty = ('<p style="color: red; position: fixed; background: url(x)" onclick="steal()">글<script>alert(1)</script></p>'
                 '<img src="https://evil.example/x.png" onerror="x()"><img src="/wms/portal/meetings/image/7/" style="width: 50%">'
                 '<a href="javascript:alert(1)">나쁜 링크</a><a href="https://jem-scm.com">좋은 링크</a>'
                 '<ul class="mt-check hack"><li class="is-done">끝</li></ul><table><tr><td colspan="2">칸</td></tr></table><hr class="mt-page-break">'
                 '<iframe src="x"></iframe><b>열린 채')
        clean = clean_html(dirty)
        for bad in ('script', 'alert', 'onclick', 'onerror', 'evil.example', 'javascript', 'position', 'url(', 'iframe', 'hack'):
            self.assertNotIn(bad, clean)
        for good in ('<p style="color: red">글</p>', '<img style="width: 50%" src="/wms/portal/meetings/image/7/" alt="">', '나쁜 링크',
                     '<a href="https://jem-scm.com" target="_blank" rel="noopener noreferrer">좋은 링크</a>',
                     '<ul class="mt-check"><li class="is-done">끝</li></ul>', '<td colspan="2">칸</td>', '<hr class="mt-page-break">',
                     '<b>열린 채</b>'):
            self.assertIn(good, clean)
        self.assertIn('<table class="mt-todo">', clean_html('<table class="mt-todo x"><tr><th>할 일</th></tr></table>'))   # 할 일 표의 칸 너비 표시는 남는다
        self.save(body=dirty)
        self.assertEqual(Meeting.objects.get().body, clean)         # 저장할 때 걸러진다

    def test_images_are_checked_and_shown_only_to_staff(self):
        upload = reverse('material:meeting_image_upload')
        bad = self.client.post(upload, {'image': SimpleUploadedFile('x.png', b'<script>not an image</script>')})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.post(upload, {'image': SimpleUploadedFile('x.exe', PNG)}).status_code, 400)
        url = self.client.post(upload, {'image': SimpleUploadedFile('캡처 화면.png', PNG)}).json()['url']
        image = MeetingImage.objects.get()
        self.assertNotIn('캡처', image.file.name)                    # 올린 파일 이름은 쓰지 않는다
        shown = self.client.get(url)
        self.assertEqual((shown.status_code, shown['Content-Type']), (200, 'image/png'))
        self.save(body=f'<p><img src="{url}"></p>')
        image.refresh_from_db()
        self.assertEqual(image.meeting, Meeting.objects.get())     # 저장하면 그 회의의 그림이 된다
        self.client.force_login(self.vendor)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_print_page_has_the_form_and_comments_only_when_asked(self):
        self.save(body='<p>결정 사항</p>')
        meeting = Meeting.objects.get()
        MeetingComment.objects.create(meeting=meeting, author=self.kim, text='사전 의견입니다')
        page = self.client.get(reverse('material:meeting_print', args=[meeting.pk])).content.decode()
        for text in ('LOGO.png', '회의록', '주간 생산 회의', '2층 회의실', '김참석', '이참석', '결정 사항', 'href="?sign=1">결재칸 넣기', 'href="?comments=1">의견 넣기'):
            self.assertIn(text, page)
        for text in ('사전 의견입니다', '<td>검토</td>', '<td>승인</td>'):             # 의견과 결재칸은 고를 때만 넣는다
            self.assertNotIn(text, page)
        with_comments = self.client.get(reverse('material:meeting_print', args=[meeting.pk]) + '?comments=1').content.decode()
        self.assertIn('사전 의견입니다', with_comments)
        self.assertIn('href="?comments=1&amp;sign=1">결재칸 넣기', with_comments)       # 하나를 고른 채로 다른 것도 고를 수 있다
        with_sign = self.client.get(reverse('material:meeting_print', args=[meeting.pk]) + '?sign=1').content.decode()
        for text in ('<td>작성</td><td>검토</td><td>승인</td>', 'href="?">결재칸 빼기'):
            self.assertIn(text, with_sign)

    def test_only_the_writer_or_the_comment_owner_can_delete(self):
        self.save()
        meeting = Meeting.objects.get()
        comment = MeetingComment.objects.create(meeting=meeting, author=self.kim, text='의견')
        self.client.force_login(self.lee)
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))
        self.client.post(reverse('material:meeting_delete', args=[meeting.pk]))
        self.assertTrue(MeetingComment.objects.exists() and Meeting.objects.exists())
        self.client.force_login(self.kim)
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))
        self.assertFalse(MeetingComment.objects.exists())
        self.client.force_login(self.writer)
        self.client.post(reverse('material:meeting_delete', args=[meeting.pk]))
        self.assertFalse(Meeting.objects.exists())

    def test_menu_shows_meetings_and_the_renamed_common_group(self):
        User.objects.filter(pk=self.writer.pk).update(is_superuser=True)
        page = self.client.get(reverse('material:meeting_list')).content.decode()
        self.assertIn('현장공통', page)
        self.assertIn('collapseTeamwork', page)                    # '회의실' 묶음 아래에 '회의 관리'가 있다
        self.assertRegex(page, r'bi-people"></i></div>\s*회의실\s')
        self.assertIn('회의 관리', page)
        self.assertIn('>회의 관리</a>', page)
        self.assertNotIn('현장 지원', page)
        self.assertIn(reverse('material:meeting_new'), page)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class MeetingFormatTests(TestCase):
    """회의 양식: 안건별 추진 현황, 손익 참고자료, 다음 회의 필수 보고 안건, 다음 회의 소집, 참석자만 보기."""

    def setUp(self):
        self.writer = person('writer', email='writer@example.com', name='김작성')
        self.kim = person('kim', name='김참석')
        self.lee = person('lee', name='이남남')                                  # 참석자가 아니다
        self.client.force_login(self.writer)

    def save(self, rows, pk=None, **over):
        url = reverse('material:meeting_edit', args=[pk]) if pk else reverse('material:meeting_new')
        data = {'title': '거점 운영회의', 'meeting_at': '2026-12-20T10:00', 'status': 'PLANNED', 'body': '',
                'attendees': [self.kim.pk], 'rows': json.dumps(rows)}
        data.update(over)
        return self.client.post(url, data)

    def rows(self, **over):
        rows = {'guests': [{'company': '경신', 'name': '홍길동', 'title': '부장'}, {'company': '', 'name': '', 'title': '직책만'},
                           {'company': '', 'name': '박외부', 'title': ''}],
                'topics': [{'id': None, 'title': '납기 점검', 'dept': '생산1팀'}, {'id': None, 'title': '', 'dept': ''},
                           {'id': None, 'title': '불량 대책', 'dept': ''}],
                'followups': [{'title': '금형 수리 일정', 'dept': '금형개발팀'}, {'title': '  ', 'dept': '버려짐'}]}
        rows.update(over)
        return rows

    def report(self, topic, **over):
        data = {'plan': '주 2회 점검', 'progress': '12월 물량 확인', 'status': 'DOING'}
        steps = over.pop('steps', [{'text': '1월 계획 수립', 'due_date': '2026-12-01', 'owner': '김참석'}])   # 후속업무 줄: 할 일 / 목표 일정 / 담당자
        self.live(topic.meeting_id, what='steps', id=topic.pk, rows=json.dumps(steps))
        data.update(over)
        for field, value in data.items():                                      # 보기 화면은 고친 칸 하나씩 보낸다
            response = self.live(topic.meeting_id, what='topic', id=topic.pk, field=field, value=value)
        return response

    def live(self, pk, **data):
        return self.client.post(reverse('material:meeting_live_save', args=[pk]), data)

    def test_rows_are_saved_and_shown(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        self.assertEqual(meeting.agenda, '납기 점검\n불량 대책')                # 소집 메일에 들어갈 안건 글은 안건 제목으로 만든다
        self.assertEqual([(t.title, t.dept) for t in meeting.topics.all()], [('납기 점검', '생산1팀'), ('불량 대책', '')])   # 빈 줄은 버린다
        self.assertEqual([(f.title, f.dept) for f in meeting.followups.all()], [('금형 수리 일정', '금형개발팀')])
        self.assertEqual(meeting.other_attendees, '홍길동 부장 (경신), 박외부')       # 소속도 이름도 없는 줄은 버린다
        self.assertEqual([(g.company, g.name, g.title) for g in meeting.guests.all()], [('경신', '홍길동', '부장'), ('', '박외부', '')])
        form = self.client.get(reverse('material:meeting_edit', args=[meeting.pk]))
        self.assertEqual(form.context['rows']['guests'][0], {'company': '경신', 'name': '홍길동', 'title': '부장'})
        self.assertIn('id="mtGuests"', form.content.decode())
        self.report(meeting.topics.first())
        shown = self.client.get(reverse('material:meeting_detail', args=[meeting.pk]))
        self.assertEqual(shown.context['followups_data'], [{'title': '금형 수리 일정', 'dept': '금형개발팀'}])   # 보고 안건은 화면 스크립트가 그린다
        topic_pk = str(meeting.topics.first().pk)                               # 후속업무 줄도 화면 스크립트가 그린다
        self.assertEqual(shown.context['steps_data'][topic_pk], [{'text': '1월 계획 수립', 'due_date': '2026-12-01', 'owner': '김참석'}])
        page = shown.content.decode()
        for text in ('안건별 추진 현황', '납기 점검', '생산1팀', '12월 물량 확인', '주 2회 점검', 'class="mf-steps"', '후속업무 추가',
                     '다음 회의 필수 보고 안건', 'id="mfFollowups"', '홍길동 부장 (경신)', '다음 회의 소집', '회의록 확정', 'id="mtArea"'):
            self.assertIn(text, page)
        for gone in ('결정 사항', '내 할 일', 'md-task', '손익 참고자료'):             # 없앤 칸, 일반 회의에는 없는 손익 칸
            self.assertNotIn(gone, page)
        printed = self.client.get(reverse('material:meeting_print', args=[meeting.pk])).content.decode()
        for text in ('안건별 추진 현황', '12월 물량 확인', '다음 회의 필수 보고 안건', '금형 수리 일정 (금형개발팀)', '홍길동 부장 (경신), 박외부'):
            self.assertIn(text, printed)
        self.assertIn('0/2', self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertIn('거점 운영회의', self.client.get(reverse('material:meeting_list') + '?q=물량').content.decode())

    def test_saving_the_form_again_keeps_what_attendees_reported(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        first, second = meeting.topics.all()
        self.report(first)
        kept = {'id': first.pk, 'title': '납기 점검 (수정)', 'dept': '생산2팀'}
        self.save(self.rows(topics=[{'id': None, 'title': '새 안건', 'dept': ''}, kept]), pk=meeting.pk)
        self.assertEqual([(t.pk == first.pk, t.title, t.progress, t.status) for t in meeting.topics.all()],
                         [(False, '새 안건', '', ''), (True, '납기 점검 (수정)', '12월 물량 확인', 'DOING')])
        self.assertFalse(MeetingTopic.objects.filter(pk=second.pk).exists())       # 지운 줄은 없어진다

    def test_attendees_fill_in_fields_until_the_writer_confirms(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        topic = meeting.topics.first()
        detail = reverse('material:meeting_detail', args=[meeting.pk])
        self.client.force_login(self.lee)                                      # 참석자가 아니면 적지 못한다
        self.report(topic)
        topic.refresh_from_db()
        self.assertEqual(topic.progress, '')
        self.client.force_login(self.kim)
        self.assertIn('data-live="progress"', self.client.get(detail).content.decode())   # 참석자에게는 바로 적는 칸으로 나온다
        state = self.report(topic, status='아무 값', steps=[{'text': '금형 온도 재설정', 'due_date': '날짜 아님', 'owner': '이생산'}, {'text': ' ', 'due_date': '', 'owner': ''},
                                                         {'text': '2주 추적', 'due_date': '2026-12-30', 'owner': ''}, '줄이 아님']).json()
        topic.refresh_from_db()
        self.assertEqual((topic.progress, topic.status, topic.reported_by), ('12월 물량 확인', '', '김참석'))
        # 후속업무는 여러 줄: 빈 줄은 버리고, 틀린 날짜는 비운다
        self.assertEqual([(s.text, s.due_date and s.due_date.isoformat(), s.owner) for s in topic.steps.all()],
                         [('금형 온도 재설정', None, '이생산'), ('2주 추적', '2026-12-30', '')])
        self.assertEqual(state['topics'][0]['steps'][1], {'text': '2주 추적', 'due_date': '2026-12-30', 'owner': ''})
        self.assertFalse(self.live(meeting.pk, what='steps', id=999999, rows='[]').json()['ok'])
        printed = self.client.get(reverse('material:meeting_print', args=[meeting.pk])).content.decode()
        self.assertIn('<td>2주 추적</td><td>2026-12-30</td><td>-</td>', printed)
        self.assertEqual((state['ok'], state['locked'], state['topics'][0]['progress']), (True, False, '12월 물량 확인'))
        self.assertFalse(self.live(meeting.pk, what='topic', id=topic.pk, field='title', value='제목 바꾸기').json()['ok'])   # 정해진 칸만 받는다
        self.live(meeting.pk, what='followups', rows=json.dumps([{'title': '새 보고 안건', 'dept': '영업팀'}, {'title': ' ', 'dept': 'x'}]))
        self.assertEqual([(f.title, f.dept) for f in meeting.followups.all()], [('새 보고 안건', '영업팀')])
        self.client.post(reverse('material:meeting_close', args=[meeting.pk]))     # 확정은 작성자만 한다
        meeting.refresh_from_db()
        self.assertEqual(meeting.status, 'PLANNED')
        self.client.force_login(self.writer)
        self.client.post(reverse('material:meeting_close', args=[meeting.pk]))
        meeting.refresh_from_db()
        self.assertEqual(meeting.status, 'DONE')
        page = self.client.get(detail).content.decode()                        # 확정하면 작성자도 고칠 수 없다
        for gone in ('data-live="progress"', 'id="mtArea"', '회의록 확정'):
            self.assertNotIn(gone, page)
        self.assertIn('확정 풀기', page)
        refused = self.report(topic, progress='확정 뒤에 고침')
        self.assertEqual((refused.status_code, refused.json()['locked']), (403, True))
        self.assertEqual(self.live(meeting.pk, what='body', html='<p>확정 뒤</p>').status_code, 403)
        topic.refresh_from_db()
        self.assertEqual(topic.progress, '12월 물량 확인')
        self.assertRedirects(self.client.get(reverse('material:meeting_edit', args=[meeting.pk])), detail)   # 확정한 회의는 개요·안건도 못 고친다
        self.client.post(reverse('material:meeting_reopen', args=[meeting.pk]))    # 작성자가 확정을 풀면 다시 고친다
        self.report(topic, progress='풀고 고침', status='DONE')
        topic.refresh_from_db()
        self.assertEqual((topic.progress, topic.status), ('풀고 고침', 'DONE'))

    def test_topics_are_added_from_the_view_screen(self):
        self.save(self.rows(topics=[]))
        meeting = Meeting.objects.get()
        detail = reverse('material:meeting_detail', args=[meeting.pk])
        page = self.client.get(detail).content.decode()
        self.assertIn('id="mfTopicAdd"', page)                                 # 안건이 없으면 추가 줄을 처음부터 열어 둔다
        self.assertIn('<div class="mf-new" id="mfTopicNew">', page)
        self.assertNotIn('안건이 아직 없습니다', page)
        self.client.force_login(self.kim)                                      # 참석자도 안건을 올린다
        self.assertFalse(self.live(meeting.pk, what='topic_add', title='  ', dept='생산팀').json()['ok'])   # 제목 없는 안건은 받지 않는다
        state = self.live(meeting.pk, what='topic_add', title='납기 점검', dept='생산1팀').json()
        self.live(meeting.pk, what='topic_add', title='불량 대책')
        self.assertEqual((state['ok'], len(state['topics'])), (True, 1))
        self.assertEqual([(t.order, t.title, t.dept, t.reported_by) for t in meeting.topics.all()],
                         [(0, '납기 점검', '생산1팀', '김참석'), (1, '불량 대책', '', '김참석')])
        meeting.refresh_from_db()
        self.assertEqual(meeting.agenda, '납기 점검\n불량 대책')                # 소집 메일·찾기에 쓰는 안건 글에도 붙는다
        page = self.client.get(detail).content.decode()
        self.assertIn('<div class="mf-new d-none" id="mfTopicNew">', page)    # 안건이 있으면 [안건 추가]를 눌러야 열린다
        self.assertIn('data-live="progress"', page)
        for topic in meeting.topics.all():                                      # 오른쪽 도구 막대에서 안건마다 바로 간다
            self.assertIn(f'<a class="go" href="#topic{topic.pk}" data-topic="{topic.pk}"', page)
        for spot in ('href="#minutes"', 'id="mdRailBack"', 'id="mdRailWrite"', 'id="mdRailTopic"', 'id="minutes"', 'id="comments"'):
            self.assertIn(spot, page)
        self.client.force_login(self.lee)                                      # 참석자가 아니면 못 올린다
        self.live(meeting.pk, what='topic_add', title='남의 안건')
        self.client.force_login(self.writer)
        self.client.post(reverse('material:meeting_close', args=[meeting.pk]))
        self.assertEqual(self.live(meeting.pk, what='topic_add', title='확정 뒤').status_code, 403)   # 확정하면 못 올린다
        self.assertNotIn('id="mfTopicAdd"', self.client.get(detail).content.decode())
        self.assertEqual(meeting.topics.count(), 2)

    def test_last_meetings_to_dos_get_a_result_each(self):
        self.save(self.rows(topics=[{'id': None, 'title': '납기 점검', 'dept': '생산1팀'}]))
        meeting = Meeting.objects.get()
        self.report(meeting.topics.get(), steps=[{'text': '1월 계획 수립', 'due_date': '2026-12-01', 'owner': '김참석'},
                                                 {'text': '금형 점검', 'due_date': '', 'owner': ''}])
        self.client.post(reverse('material:meeting_next', args=[meeting.pk]), {'meeting_date': '2027-01-20', 'meeting_time': '10:00'})
        topic = Meeting.objects.exclude(pk=meeting.pk).get().topics.get(title='납기 점검')
        # 지난 회의 후속업무가 줄마다 '지난 회의 할 일'로 넘어온다
        self.assertEqual(topic.checks, [{'text': '1월 계획 수립', 'due': '12/01', 'owner': '김참석', 'result': '', 'state': ''},
                                        {'text': '금형 점검', 'due': '', 'owner': '', 'result': '', 'state': ''}])
        detail = reverse('material:meeting_detail', args=[topic.meeting_id])
        page = self.client.get(detail).content.decode()
        for text in ('지난 회의 할 일', '이번 결과', 'class="form-control mf-quiet c-result"', '그 밖의 진척 현황'):
            self.assertIn(text, page)
        self.assertEqual(page.count('data-live="plan"'), 1)                    # 이월 안건은 추진 계획 칸 대신 할 일 줄로, 필수 보고 안건만 추진 계획 칸
        self.assertFalse(self.live(topic.meeting_id, what='checks', id=topic.pk, rows=json.dumps([{'result': '한 줄만'}])).json()['ok'])   # 줄 수가 다르면 받지 않는다
        state = self.live(topic.meeting_id, what='checks', id=topic.pk,
                          rows=json.dumps([{'result': '수립 완료', 'state': 'DONE', 'text': '글은 못 바꿈'}, {'result': '', 'state': '아무 값'}])).json()
        topic.refresh_from_db()
        self.assertEqual([(r['text'], r['result'], r['state']) for r in topic.checks], [('1월 계획 수립', '수립 완료', 'DONE'), ('금형 점검', '', '')])
        self.assertEqual(state['topics'][0]['checks'][0]['result'], '수립 완료')
        self.client.post(reverse('material:meeting_close', args=[topic.meeting_id]))
        page = self.client.get(detail).content.decode()                        # 확정한 뒤에는 결과 표로 보인다
        self.assertIn('<span class="mf-state is-green">완료</span>', page)
        self.assertIn('수립 완료', self.client.get(reverse('material:meeting_print', args=[topic.meeting_id])).content.decode())

    def test_status_changed_in_the_latest_meeting_goes_back_to_earlier_meetings(self):
        self.save(self.rows(topics=[{'id': None, 'title': '납기 점검', 'dept': ''}, {'id': None, 'title': '불량 대책', 'dept': ''}]))
        first = Meeting.objects.get()
        for topic in first.topics.all():
            self.live(first.pk, what='topic', id=topic.pk, field='status', value='DOING')
        self.client.post(reverse('material:meeting_close', args=[first.pk]))   # 확정한 이전 회의도 상태는 따라 바뀐다
        self.client.post(reverse('material:meeting_next', args=[first.pk]), {'meeting_date': '2027-01-20', 'meeting_time': '10:00'})
        second = Meeting.objects.get(previous=first)
        self.client.post(reverse('material:meeting_next', args=[second.pk]), {'meeting_date': '2027-01-27', 'meeting_time': '10:00'})
        third = Meeting.objects.get(previous=second)
        second.topics.filter(title='불량 대책').delete()                        # 중간 회의에 없는 안건은 거기서 멈춘다
        for title in ('납기 점검', '불량 대책'):
            self.live(third.pk, what='topic', id=third.topics.get(title=title).pk, field='status', value='DONE')
        status = lambda meeting, title: meeting.topics.get(title=title).status
        self.assertEqual([status(m, '납기 점검') for m in (first, second, third)], ['DONE', 'DONE', 'DONE'])
        self.assertEqual((status(first, '불량 대책'), status(third, '불량 대책')), ('DOING', 'DONE'))
        self.live(third.pk, what='topic', id=third.topics.get(title='납기 점검').pk, field='status', value='DOING')   # 잘못 눌러 되돌리면 이전 회의도 되돌린다
        self.assertEqual([status(m, '납기 점검') for m in (first, second)], ['DOING', 'DOING'])

    def test_old_carried_plans_are_split_into_to_dos_and_the_title_shows_the_next_date(self):
        from datetime import date
        from material import meeting_format
        from material.models import MeetingTopicStep
        self.save(self.rows(topics=[{'id': None, 'title': '납기 점검', 'dept': ''}]))
        topic = Meeting.objects.get().topics.get()
        MeetingTopic.objects.filter(pk=topic.pk).update(source='CARRY', plan='시험 (시험팀, 01/16까지)\n대책서 회신\n치수검토 (12/22까지)')
        topic.refresh_from_db()
        self.assertEqual([(r['text'], r['due'], r['owner']) for r in meeting_format.check_rows(topic)],
                         [('시험', '01/16', '시험팀'), ('대책서 회신', '', ''), ('치수검토', '12/22', '')])   # 이 기능 전에 넘어온 안건도 줄로 나눈다
        steps = [MeetingTopicStep(due_date=date(2026, 12, 30)), MeetingTopicStep(due_date=date(2026, 12, 20)), MeetingTopicStep()]
        self.assertEqual(meeting_format.due_badge(steps, 'DOING', date(2026, 12, 10)), ('다음 12/20', False))
        self.assertEqual(meeting_format.due_badge(steps, 'DOING', date(2026, 12, 22)), ('12/20 지남', True))
        self.assertEqual(meeting_format.due_badge(steps, 'DONE', date(2026, 12, 22)), ('', False))   # 끝난 안건은 일정을 띄우지 않는다

    def test_closed_meeting_is_reopened_only_by_an_administrator(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        detail = reverse('material:meeting_detail', args=[meeting.pk])

        def step(name):
            self.client.post(reverse('material:' + name, args=[meeting.pk]))
            meeting.refresh_from_db()
            return meeting.status
        self.assertEqual(step('meeting_end'), 'PLANNED')                       # 회의록을 확정해야 종결할 수 있다
        self.assertIn('개요·안건 고치기', self.client.get(detail).content.decode())
        self.assertEqual(step('meeting_close'), 'DONE')
        page = self.client.get(detail).content.decode()                        # 확정하면 [개요·안건 고치기] 자리가 [회의 종결]이 된다
        self.assertIn('회의 종결', page)
        self.assertNotIn('개요·안건 고치기', page)
        self.client.force_login(self.kim)                                      # 종결은 소집자만 한다
        self.assertEqual(step('meeting_end'), 'DONE')
        self.assertNotIn('회의 종결', self.client.get(detail).content.decode())
        self.client.force_login(self.writer)
        self.assertEqual(step('meeting_end'), 'CLOSED')
        page = self.client.get(detail).content.decode()
        for gone in ('종결 풀기', '확정 풀기', '개요·안건 고치기', '지우기', 'data-live="progress"', 'id="mdFileForm"'):
            self.assertNotIn(gone, page)
        self.assertIn('>종결</span>', page)
        self.assertIn('>종결</span>', self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertEqual(step('meeting_unend'), 'CLOSED')                      # 종결한 뒤에는 소집자도 풀거나 고치거나 지우지 못한다
        self.assertEqual(step('meeting_reopen'), 'CLOSED')
        self.assertRedirects(self.client.get(reverse('material:meeting_edit', args=[meeting.pk])), detail)
        self.client.post(reverse('material:meeting_delete', args=[meeting.pk]))
        self.client.post(reverse('material:meeting_file_upload', args=[meeting.pk]), {'files': [SimpleUploadedFile('a.pdf', b'%PDF-1.4 x')]})
        self.assertEqual((Meeting.objects.count(), meeting.files.count()), (1, 0))
        self.assertEqual(self.live(meeting.pk, what='body', html='<p>종결 뒤</p>').status_code, 403)
        admin = User.objects.create_superuser('boss', password='x')
        self.client.force_login(admin)                                         # 관리자만 종결을 푼다
        self.assertIn('종결 풀기', self.client.get(detail).content.decode())
        self.assertEqual(step('meeting_unend'), 'DONE')

    def test_minutes_are_written_by_one_person_at_a_time_and_others_see_them(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        live = reverse('material:meeting_live', args=[meeting.pk])
        self.client.force_login(self.lee)                                      # 참석자가 아니면 받지도 넣지도 못한다
        self.assertEqual(self.client.get(live).status_code, 302)
        self.live(meeting.pk, what='body', html='<p>남의 회의</p>')
        self.client.force_login(self.kim)
        first = self.live(meeting.pk, what='body', html='<p onclick="x()">김참석이 씀<script>alert(1)</script></p>').json()
        meeting.refresh_from_db()
        self.assertEqual((meeting.body, meeting.body_rev, meeting.body_writer), ('<p>김참석이 씀</p>', 1, self.kim))   # 저장할 때 걸러진다
        self.assertEqual((first['ok'], first['body']['mine'], first['body']['rev'], 'html' in first['body']), (True, True, 1, False))
        self.client.force_login(self.writer)                                   # 다른 사람이 쓰는 동안에는 넣지 못하고, 그 사람 글을 받는다
        held = self.live(meeting.pk, what='body', html='<p>작성자가 끼어듦</p>', rev=0).json()
        self.assertEqual((held['ok'], held['body']['writer'], held['body']['mine'], held['body']['html']), (False, '김참석', False, '<p>김참석이 씀</p>'))
        seen = self.client.get(live + '?rev=1').json()
        self.assertEqual((seen['body']['writer'], 'html' in seen['body']), ('김참석', False))   # 이미 가진 글은 다시 보내지 않는다
        Meeting.objects.filter(pk=meeting.pk).update(body_writer_at=timezone.now() - timedelta(seconds=25))   # 한동안 안 치면 차례가 넘어간다
        taken = self.live(meeting.pk, what='body', html='<p>작성자가 이어 씀</p>').json()
        self.assertEqual((taken['ok'], taken['body']['rev']), (True, 2))
        self.client.force_login(self.kim)
        self.assertFalse(self.live(meeting.pk, what='body', html='<p>김참석이 다시</p>').json()['ok'])
        self.client.force_login(self.writer)
        self.live(meeting.pk, what='body_release')                             # 칸을 떠나면 바로 넘어간다
        self.client.force_login(self.kim)
        self.assertTrue(self.live(meeting.pk, what='body', html='<p>김참석이 다시</p>').json()['ok'])
        self.live(meeting.pk, what='pnl', key='sales', col='1', value='1,200,000')
        self.live(meeting.pk, what='pnl', key='nothing', col='1', value='5')
        meeting.refresh_from_db()
        self.assertEqual((meeting.body, meeting.pnl['sales'], set(meeting.pnl)), ('<p>김참석이 다시</p>', [None, 1200000],
                                                                             {'sales', 'material', 'defect', 'labor', 'expense', 'sga'}))
        # 작성자가 개요·안건을 다시 저장해도 보기 화면에서 적은 것은 그대로 남는다
        self.client.force_login(self.writer)
        self.live(meeting.pk, what='followups', rows=json.dumps([{'title': '남아야 하는 보고 안건', 'dept': ''}]))
        rows = self.rows()
        del rows['followups']
        self.client.post(reverse('material:meeting_edit', args=[meeting.pk]),
                         {'title': '제목만 바꿈', 'attendees': [self.kim.pk], 'rows': json.dumps(rows)})
        meeting.refresh_from_db()
        self.assertEqual((meeting.title, meeting.body, meeting.pnl['sales'], meeting.status), ('제목만 바꿈', '<p>김참석이 다시</p>', [None, 1200000], 'PLANNED'))
        self.assertEqual([f.title for f in meeting.followups.all()], ['남아야 하는 보고 안건'])

    def test_only_attendees_see_a_meeting(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        comment = MeetingComment.objects.create(meeting=meeting, author=self.kim, text='의견')
        self.client.force_login(self.lee)
        self.assertNotIn('거점 운영회의', self.client.get(reverse('material:meeting_list')).content.decode())
        for name in ('meeting_detail', 'meeting_print'):
            self.assertRedirects(self.client.get(reverse(f'material:{name}', args=[meeting.pk])), reverse('material:meeting_list'))
        self.client.post(reverse('material:meeting_comment', args=[meeting.pk]), {'text': '남의 회의에 의견'})
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))
        self.assertEqual([c.text for c in MeetingComment.objects.all()], ['의견'])
        self.client.force_login(self.kim)
        self.assertIn('거점 운영회의', self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertEqual(self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).status_code, 200)
        self.client.force_login(person('boss', is_superuser=True))             # 관리자는 모두 본다
        self.assertIn('거점 운영회의', self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertEqual(self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).status_code, 200)

    def test_profit_table_only_for_the_profit_meeting_form(self):
        pnl = {'sales': ['1,000,000', 1200000], 'material': [400000, 500000], 'defect': [None, 10000], 'labor': ['', ''],
               'expense': ['글자', 90000], 'sga': [100000, 100000], 'junk': [1, 2]}
        self.save(self.rows(), kind='PNL', site='아산', organizer='생산기획팀', pnl_period='2026-11', pnl=json.dumps(pnl))
        meeting = Meeting.objects.get()
        self.assertEqual((meeting.kind, meeting.site, meeting.organizer, meeting.pnl_period), ('PNL', '아산', '생산기획팀', '2026-11'))
        self.assertEqual(meeting.pnl, {'sales': [1000000, 1200000], 'material': [400000, 500000], 'defect': [None, 10000],
                                       'labor': [None, None], 'expense': [None, 90000], 'sga': [100000, 100000]})
        page = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        # 영업이익 = 매출 − 나머지: 예상 1,000,000−500,000 / 확정 1,200,000−700,000, 이익률 50.0% → 41.7%
        for text in ('손익 참고자료', '2026년 11월', '아산', '생산기획팀', '경영점검회의', 'data-pnl="sales" data-col="1" value="1,200,000"',
                     '<td>500,000</td><td>500,000</td><td>0</td>', '<td>50.0%</td><td>41.7%</td><td>-8.3%p</td>'):
            self.assertIn(text, page)
        printed = self.client.get(reverse('material:meeting_print', args=[meeting.pk])).content.decode()
        for text in ('손익 참고자료', '<td>1,000,000</td><td>1,200,000</td><td>200,000</td>', '<td>50.0%</td><td>41.7%</td><td>-8.3%p</td>'):
            self.assertIn(text, printed)
        form = self.client.get(reverse('material:meeting_edit', args=[meeting.pk])).content.decode()
        self.assertIn('mx-auto is-pnl"', form)
        self.client.post(reverse('material:meeting_invite', args=[meeting.pk]))    # 소집 메일에는 손익 숫자를 넣지 않는다
        self.assertTrue(mail.outbox)
        self.assertNotIn('1,200,000', mail.outbox[0].alternatives[0][0])
        self.save(self.rows(topics=[]), pk=meeting.pk, kind='PNL', pnl=json.dumps({}))            # 숫자를 아직 안 넣었어도 인쇄에는 손익 표가 나온다
        self.assertIn('손익 참고자료', self.client.get(reverse('material:meeting_print', args=[meeting.pk])).content.decode())
        self.save(self.rows(topics=[]), pk=meeting.pk, kind='', pnl=json.dumps(pnl))   # 일반 회의로 바꾸면 손익 칸이 안 보인다
        page = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        self.assertNotIn('손익 참고자료', page)
        self.assertNotIn('is-pnl', self.client.get(reverse('material:meeting_edit', args=[meeting.pk])).content.decode().split('<form', 1)[1][:200])

    def test_next_meeting_takes_unfinished_and_must_report_topics(self):
        self.save(self.rows(topics=[{'id': None, 'title': '납기 점검', 'dept': '생산1팀'}, {'id': None, 'title': '불량 대책', 'dept': ''},
                                    {'id': None, 'title': '금형 수리 일정', 'dept': ''}]),
                  kind='PNL', site='아산', pnl=json.dumps({'sales': [100, 200]}), body='<p>지난 회의록</p>')
        meeting = Meeting.objects.get()
        first, second, third = meeting.topics.all()
        self.report(first, status='DOING')
        self.report(second, status='DONE')                                     # 끝난 안건은 넘기지 않는다
        self.client.force_login(self.kim)                                      # 작성자만 소집한다
        self.client.post(reverse('material:meeting_next', args=[meeting.pk]))
        self.assertEqual(Meeting.objects.count(), 1)
        self.client.force_login(self.writer)
        page = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        for part in ('type="date" name="meeting_date" id="mdNextAt"', 'type="time" name="meeting_time"', 'value="10:00"'):
            self.assertIn(part, page)                                          # 소집할 때 다음 회의 날짜와 시각을 받는다. 시각은 지금 회의 시각이 미리 들어 있다
        response = self.client.post(reverse('material:meeting_next', args=[meeting.pk]), {'meeting_date': '2027-01-20', 'meeting_time': '14:30'})
        new = Meeting.objects.exclude(pk=meeting.pk).get()
        self.assertRedirects(response, reverse('material:meeting_edit', args=[new.pk]))
        self.assertEqual((new.title, new.kind, new.site, new.previous, new.status, new.body, new.pnl),
                         ('거점 운영회의', 'PNL', '아산', meeting, 'PLANNED', '', {}))
        self.assertEqual(timezone.localtime(new.meeting_at).strftime('%Y-%m-%d %H:%M'), '2027-01-20 14:30')
        meeting.refresh_from_db()
        self.assertEqual(meeting.status, 'DONE')                               # 다음 회의를 소집하면 이전 회의록은 확정된다
        self.assertEqual(set(new.attendees.all()), {self.writer, self.kim})
        self.assertEqual([g.name for g in new.guests.all()], ['홍길동', '박외부'])
        # 끝나지 않은 안건(이월)이 먼저, 그다음 필수 보고 안건. 제목이 같은 것은 한 번만. 후속 계획이 새 회의의 추진 계획이 된다
        self.assertEqual([(t.title, t.dept, t.source, t.plan, t.progress, t.status) for t in new.topics.all()],
                         [('납기 점검', '생산1팀', 'CARRY', '1월 계획 수립 (김참석, 12/01까지)', '', ''), ('금형 수리 일정', '', 'CARRY', '', '', '')])
        previous_link = f'href="{reverse("material:meeting_detail", args=[meeting.pk])}" target="_blank"'
        form = self.client.get(reverse('material:meeting_edit', args=[new.pk])).content.decode()
        self.assertIn(previous_link, form)                                     # 새 회의에서 이전 회의록을 새 탭으로 연다
        self.assertIn('이전 회의록 보기', form)
        page = self.client.get(reverse('material:meeting_detail', args=[new.pk])).content.decode()
        self.assertIn(previous_link, page)
        self.assertIn('이월', page)
        self.assertRedirects(self.client.post(reverse('material:meeting_next', args=[meeting.pk])),
                             reverse('material:meeting_detail', args=[new.pk]))    # 두 번 눌러도 하나만 생긴다
        self.assertEqual(Meeting.objects.count(), 2)
        old = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        self.assertIn('다음 회의 열기', old)
        # 새 회의에서 다시 소집하면 그 회의(직전 회의)가 이전 회의록으로 이어진다. 맨 처음 회의가 아니다
        self.client.post(reverse('material:meeting_next', args=[new.pk]), {'meeting_date': '2027-02-20'})   # 날짜만 보내도 된다: 시각은 직전 회의와 같게
        third = Meeting.objects.exclude(pk__in=[meeting.pk, new.pk]).get()
        self.assertEqual(third.previous, new)
        self.assertEqual(timezone.localtime(third.meeting_at).strftime('%Y-%m-%d %H:%M'), '2027-02-20 14:30')
        for name in ('meeting_detail', 'meeting_edit'):
            page = self.client.get(reverse('material:' + name, args=[third.pk])).content.decode()
            self.assertIn(f'href="{reverse("material:meeting_detail", args=[new.pk])}" target="_blank"', page)
            self.assertNotIn(previous_link, page)
            self.assertIn("window.open(this.href, 'mtPrevious'", page)          # 이전 회의록은 따로 뜨는 창으로 연다
        self.assertNotIn('다음 회의 소집', old)

    def test_convening_department_is_picked_from_a_list(self):
        person('park', name='박직원').profile.__class__.objects.filter(user__username='park').update(department='시험부서')
        form = self.client.get(reverse('material:meeting_new')).content.decode()
        for part in ('<select name="organizer"', '<option value="생산기획팀"', '<option value="시험부서"'):
            self.assertIn(part, form)                                          # 소집부서는 목록에서 고른다 (가입 신청 부서 + 직원 계정의 부서)
        self.save(self.rows(), organizer='옛 이름 부서')
        meeting = Meeting.objects.get()
        self.assertEqual(meeting.organizer, '옛 이름 부서')
        self.assertIn('<option value="옛 이름 부서" selected', self.client.get(reverse('material:meeting_edit', args=[meeting.pk])).content.decode())   # 목록에 없는 값도 지워지지 않는다

    def test_administrators_edit_the_departments_and_their_fixed_topics(self):
        import json
        from material import meeting_presets
        from material.models import MeetingTopicPreset
        meeting_presets.save_groups(meeting_presets.DEFAULTS)
        url = reverse('material:meeting_presets')
        self.assertEqual(len(meeting_presets.groups()), 4)                     # 처음에는 프로그램에 적혀 있던 목록이 들어 있다
        self.assertNotIn(url, self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertEqual(self.client.get(url).status_code, 403)                # 관리자가 아니면 못 본다
        self.assertEqual(self.client.post(url, {'groups': '[]'}).status_code, 403)
        boss = User.objects.create_superuser('preset_boss', password='x')
        self.client.force_login(boss)
        self.assertIn(url, self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertEqual(self.client.get(url).context['groups'][0], {'name': '생산부문', 'titles': ['가동률 계획대비 실적', '불량률 계획대비 실적', '불량이슈 현황']})
        wanted = [{'name': ' 품질부문 ', 'titles': ['고객 불만 현황', '', '고객 불만 현황', '공정 불량 추이']},
                  {'name': '', 'titles': ['이름 없는 부문']}, {'name': '빈 부문', 'titles': []},
                  {'name': '품질부문', 'titles': ['겹치는 부문']}, {'name': '공통', 'titles': ['출장 및 내방객 현황']}]
        self.assertRedirects(self.client.post(url, {'groups': json.dumps(wanted)}), url)
        self.assertEqual(meeting_presets.groups(), [('품질부문', ['고객 불만 현황', '공정 불량 추이']), ('공통', ['출장 및 내방객 현황'])])
        offered = self.client.get(reverse('material:meeting_new')).context['required_topics']
        self.assertEqual(offered[0], {'code': '고객 불만 현황', 'name': '품질부문'})    # 소집 화면이 고친 목록을 쓴다
        self.client.post(url, {'groups': 'not json'})
        self.assertEqual(MeetingTopicPreset.objects.count(), 3)                # 읽지 못한 내용으로는 지우지 않는다

    def test_a_department_meeting_remembers_its_department(self):
        self.save(self.rows(), kind='G:생산부문')
        meeting = Meeting.objects.get()
        self.assertEqual((meeting.kind, meeting.section), ('', '생산부문'))
        self.assertIn('data-section="생산부문"', self.client.get(reverse('material:meeting_edit', args=[meeting.pk])).content.decode())
        self.assertContains(self.client.get(reverse('material:meeting_list')), '<span class="ml-mine">생산부문</span>')
        self.save(self.rows(), pk=meeting.pk, kind='PNL')
        meeting.refresh_from_db()
        self.assertEqual((meeting.kind, meeting.section), ('PNL', ''))            # 다른 양식으로 바꾸면 부문은 지워진다

    def test_required_topics_are_offered_in_the_topic_fields(self):
        from material import meeting_presets
        meeting_presets.save_groups(meeting_presets.DEFAULTS)
        response = self.client.get(reverse('material:meeting_new'))
        offered = [item['code'] for item in response.context['required_topics']]
        for title in ('가동률 계획대비 실적', 'RFQ 진척현황', '양산품 개선활동 현황', '출장 및 내방객 현황'):
            self.assertIn(title, offered)
        self.assertEqual(len(offered), 10)
        page = response.content.decode()
        for part in ('id="mtRequiredData"', 'data-section=""', '부문별 회의'):
            self.assertIn(part, page)                                          # 소집 화면은 양식 목록에서 부문을 고르면 그 부문 안건이 들어간다
        self.assertNotIn('ErpSearchPick.attach(title', page)                   # 안건 주제 칸의 고르는 목록은 없앴다
        self.save(self.rows())
        view = self.client.get(reverse('material:meeting_detail', args=[Meeting.objects.get().pk]))
        self.assertEqual([item['code'] for item in view.context['required_topics']], offered)
        for part in ('id="mdRequiredData"', 'ErpSearchPick.attach(title'):
            self.assertIn(part, view.content.decode())                         # 보기 화면의 다음 회의 필수 보고 안건 칸도 같다

    def test_broken_rows_do_not_break_saving(self):
        for raw in ('아무 글', '[1, 2]', json.dumps({'topics': 'x', 'followups': [3, {'title': 5}], 'guests': [[1]]})):
            url = reverse('material:meeting_new')
            self.assertEqual(self.client.post(url, {'title': '깨진 값', 'status': 'PLANNED', 'rows': raw, 'pnl': '[깨짐'}).status_code, 302)
        self.assertEqual(Meeting.objects.count(), 3)
        self.assertEqual([f.title for f in Meeting.objects.order_by('id').last().followups.all()], ['5'])   # {'title': 5}는 글 '5'로 받아 준다


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', MEDIA_ROOT=tempfile.mkdtemp())
class MeetingGuestTests(TestCase):
    """비회원 링크: 열쇠가 든 주소로 그 회의만 보고, 의견을 남기고, 인쇄한다."""

    def setUp(self):
        self.writer = person('writer', email='writer@example.com', name='김작성')
        self.other = person('other', name='이직원')
        self.meeting = Meeting.objects.create(title='협력사 납기 회의', author=self.writer, agenda='납기', body='<p>본문 내용</p>',
                                              meeting_at=timezone.now() + timedelta(days=2))
        self.secret = Meeting.objects.create(title='보면 안 되는 회의', author=self.writer, body='<p>비밀</p>')
        self.client.force_login(self.writer)
        self.client.post(reverse('material:meeting_guest_reset', args=[self.meeting.pk]))
        self.meeting.refresh_from_db()
        self.key = self.meeting.guest_key
        self.client.logout()

    def url(self, name, *more):
        return reverse('material:' + name, args=[self.key, *more])

    def test_guest_sees_only_that_meeting(self):
        gate = self.client.get(self.url('meeting_guest'))
        self.assertEqual(gate.status_code, 200)
        self.assertIn('비회원으로 보기', gate.content.decode())
        self.assertEqual(gate['Referrer-Policy'], 'same-origin')                     # 열쇠가 든 주소를 바깥 사이트에 넘기지 않는다
        page = self.client.get(self.url('meeting_guest_view')).content.decode()
        for text in ('협력사 납기 회의', '본문 내용', 'id="mtArea"', 'id="gvName"', self.url('meeting_guest_print')):   # 비회원도 회의록은 쓴다
            self.assertIn(text, page)
        for hidden in ('고치기', '이 회의를 지울까요', '소집 메일', '회의 관리', 'href="' + reverse('material:meeting_list') + '"', '보면 안 되는 회의',
                       '의견 남기기', 'name="text"', '이미지 추가', 'data-live='):          # 의견·안건 칸·그림은 못 넣는다
            self.assertNotIn(hidden, page)
        self.assertEqual(self.client.get(self.url('meeting_guest_print')).status_code, 200)
        # 열쇠 없이는 아무것도 열리지 않는다
        for closed in (reverse('material:meeting_detail', args=[self.meeting.pk]), reverse('material:meeting_detail', args=[self.secret.pk]),
                       reverse('material:meeting_list'), reverse('material:meeting_print', args=[self.meeting.pk])):
            self.assertEqual(self.client.get(closed).status_code, 302)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_view', args=['x' * 43])).status_code, 404)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_view', args=[''.join(reversed(self.key))])).status_code, 404)

    def test_attendees_go_to_the_normal_screen_and_other_staff_view_as_guests(self):
        self.client.force_login(self.writer)
        self.assertRedirects(self.client.get(self.url('meeting_guest')), reverse('material:meeting_detail', args=[self.meeting.pk]))
        self.client.force_login(self.other)                                                        # 참석자가 아닌 직원은 링크로 비회원처럼 본다
        self.assertRedirects(self.client.get(self.url('meeting_guest')), self.url('meeting_guest_view'))
        page = self.client.get(self.url('meeting_guest_view')).content.decode()
        self.assertIn('본문 내용', page)
        self.assertNotIn('class="mf-write"', page)                                                 # 추진 현황을 적는 단추는 없다

    def test_guest_writes_minutes_with_a_name_but_cannot_comment(self):
        save, live = self.url('meeting_guest_live_save'), self.url('meeting_guest_live')
        self.assertFalse(self.client.post(save, {'what': 'body', 'html': '<p>이름 없이</p>', 'name': ' '}).json()['ok'])   # 이름을 적어야 쓴다
        first = self.client.post(save, {'what': 'body', 'html': '<p onclick="x()">협력사가 쓴 줄</p>', 'name': '홍길동 (경신)'}).json()
        self.meeting.refresh_from_db()
        self.assertEqual((first['ok'], first['body']['mine'], self.meeting.body, self.meeting.body_writer_name),
                         (True, True, '<p>협력사가 쓴 줄</p>', '홍길동 (경신) (비회원)'))
        for what in ('topic', 'pnl', 'followups'):                              # 회의록 말고는 못 고친다
            self.assertFalse(self.client.post(save, {'what': what, 'name': '홍길동', 'rows': '[{"title": "x"}]'}).json()['ok'])
        staff = self.client_class()                                            # 그동안 직원 화면에는 비회원이 쓰는 중으로 보이고, 직원은 넣지 못한다
        staff.force_login(self.writer)
        staff_save = reverse('material:meeting_live_save', args=[self.meeting.pk])
        held = staff.post(staff_save, {'what': 'body', 'html': '<p>직원이 끼어듦</p>'}).json()
        self.assertEqual((held['ok'], held['body']['writer'], held['body']['mine']), (False, '홍길동 (경신) (비회원)', False))
        self.client.post(save, {'what': 'body_release'})                       # [작성 완료]를 누르면 다음 사람이 쓴다
        self.assertTrue(staff.post(staff_save, {'what': 'body', 'html': '<p>직원이 이어 씀</p>'}).json()['ok'])
        seen = self.client.get(live).json()
        self.assertEqual((seen['body']['writer'], seen['body']['mine'], seen['body']['html']), ('김작성', False, '<p>직원이 이어 씀</p>'))
        self.assertFalse(self.client.post(save, {'what': 'body', 'html': '<p>비회원이 끼어듦</p>', 'name': '홍길동'}).json()['ok'])
        staff.post(reverse('material:meeting_close', args=[self.meeting.pk]))  # 확정하면 비회원도 못 쓴다
        self.assertEqual(self.client.post(save, {'what': 'body', 'html': '<p>확정 뒤</p>', 'name': '홍길동'}).status_code, 403)
        page = self.client.get(self.url('meeting_guest_view')).content.decode()
        self.assertIn('직원이 이어 씀', page)
        self.assertNotIn('id="mtArea"', page)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_live', args=['x' * 43])).status_code, 404)
        # 비회원은 의견을 남기지 못한다. 예전에 남긴 의견은 그대로 보이고 소집자가 지운다
        self.assertEqual(self.client.post(self.url('meeting_guest_view') + 'comment/', {'name': '홍길동', 'text': '의견'}).status_code, 404)
        comment = MeetingComment.objects.create(meeting=self.meeting, guest_name='홍길동 (경신)', text='예전 의견')
        self.assertIn('홍길동 (경신) (비회원)', page := self.client.get(self.url('meeting_guest_view')).content.decode())
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))            # 비회원은 지우지 못한다
        self.client.force_login(self.other)
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))            # 다른 직원도 못 지운다
        self.assertTrue(MeetingComment.objects.exists())
        self.client.force_login(self.writer)
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))
        self.assertFalse(MeetingComment.objects.exists())

    def test_link_stays_open_long_after_and_closes_only_when_remade(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(meeting_at=timezone.now() - timedelta(days=400))
        self.assertEqual(self.client.get(self.url('meeting_guest_view')).status_code, 200)           # 나중에도 회의록을 볼 수 있다
        self.client.force_login(self.other)                                                        # 작성자가 아니면 링크를 바꾸지 못한다
        self.client.post(reverse('material:meeting_guest_reset', args=[self.meeting.pk]))
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.guest_key, self.key)
        self.client.force_login(self.writer)
        self.client.post(reverse('material:meeting_guest_reset', args=[self.meeting.pk]))
        self.meeting.refresh_from_db()
        self.assertNotEqual(self.meeting.guest_key, self.key)
        self.client.logout()
        self.assertEqual(self.client.get(self.url('meeting_guest_view')).status_code, 404)           # 예전 링크는 닫힌다

    def test_guest_gets_only_that_meetings_pictures(self):
        mine = MeetingImage.objects.create(meeting=self.meeting, file=SimpleUploadedFile('a.png', PNG), uploaded_by=self.writer)
        theirs = MeetingImage.objects.create(meeting=self.secret, file=SimpleUploadedFile('b.png', PNG), uploaded_by=self.writer)
        Meeting.objects.filter(pk=self.meeting.pk).update(body=f'<img src="/wms/portal/meetings/image/{mine.pk}/" alt="">')
        page = self.client.get(self.url('meeting_guest_view')).content.decode()
        self.assertIn(self.url('meeting_guest_image', mine.pk), page)
        self.assertEqual(self.client.get(self.url('meeting_guest_image', mine.pk)).status_code, 200)
        self.assertEqual(self.client.get(self.url('meeting_guest_image', theirs.pk)).status_code, 404)
        self.assertEqual(self.client.get(reverse('material:meeting_image', args=[mine.pk])).status_code, 302)   # 원래 주소는 여전히 로그인이 필요하다


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class MeetingFileTests(TestCase):
    """첨부 파일: media 밖에 두고, 권한을 확인한 뒤에만 내려받게 한다."""

    def setUp(self):
        self.private = tempfile.mkdtemp()
        override = override_settings(PRIVATE_FILE_ROOT=self.private)
        override.enable()
        self.addCleanup(override.disable)
        self.writer = person('writer', name='김작성')
        self.kim = person('kim', name='김직원')
        self.lee = person('lee', name='이직원')
        self.vendor = person('vendor', kind='VENDOR')
        self.meeting = Meeting.objects.create(title='주간 회의', author=self.writer, meeting_at=timezone.now() + timedelta(days=1))
        self.meeting.attendees.add(self.kim, self.lee)
        self.other = Meeting.objects.create(title='다른 회의', author=self.writer)

    def upload(self, name='자료 1.pdf', data=b'%PDF-1.4 abc', meeting=None):
        meeting = meeting or self.meeting
        return self.client.post(reverse('material:meeting_file_upload', args=[meeting.pk]), {'files': [SimpleUploadedFile(name, data)]})

    def test_upload_and_download(self):
        self.client.force_login(self.kim)                                          # 작성자가 아니어도 참석자면 올린다
        self.assertEqual(self.upload().status_code, 302)
        item = MeetingFile.objects.get()
        self.assertEqual((item.name, item.size, item.uploaded_by), ('자료 1.pdf', 12, self.kim))
        self.assertTrue(item.file.path.startswith(self.private))                   # 웹 서버가 그냥 내주는 media 폴더에 두지 않는다
        self.assertNotIn('자료', item.file.name)                                    # 디스크에는 원래 이름을 남기지 않는다
        with self.assertRaises(ValueError):
            item.file.url
        page = self.client.get(reverse('material:meeting_detail', args=[self.meeting.pk])).content.decode()
        self.assertIn('자료 1.pdf', page)
        self.client.force_login(self.lee)
        response = self.client.get(reverse('material:meeting_file', args=[item.pk]))
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4 abc')
        self.assertTrue(response['Content-Disposition'].startswith('attachment;'))  # 브라우저가 열지 않고 내려받는다
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.client.force_login(person('park', name='박남남'))                       # 참석자가 아닌 직원은 받지도 올리지도 못한다
        self.assertRedirects(self.client.get(reverse('material:meeting_file', args=[item.pk])), reverse('material:meeting_list'))
        self.upload('남의 회의.pdf')
        self.assertEqual(MeetingFile.objects.count(), 1)

    def test_only_internal_staff_reach_files(self):
        self.client.force_login(self.writer)
        self.upload()
        item = MeetingFile.objects.get()
        link = reverse('material:meeting_file', args=[item.pk])
        self.client.logout()
        self.assertEqual(self.client.get(link).status_code, 302)                   # 로그인 화면으로
        self.client.force_login(self.vendor)
        self.assertEqual(self.client.get(link).status_code, 403)
        self.assertEqual(self.upload('협력사.pdf').status_code, 403)
        self.assertEqual(MeetingFile.objects.count(), 1)

    def test_limits(self):
        self.client.force_login(self.writer)
        for name in ('설치.exe', 'page.HTML', 'run.bat'):
            self.upload(name)
        self.upload('빈 파일.txt', b'')
        self.assertEqual(MeetingFile.objects.count(), 0)
        with mock.patch.object(meeting_files, 'FILE_MAX_BYTES', 10):
            self.upload('큰 파일.pdf', b'x' * 11)
        self.assertEqual(MeetingFile.objects.count(), 0)
        with mock.patch.object(meeting_files, 'MEETING_MAX_BYTES', 20):
            self.upload('a.pdf', b'x' * 12)
            self.upload('b.pdf', b'x' * 12)                                         # 회의 하나의 합계를 넘는다
            self.upload('c.pdf', b'x' * 12, meeting=self.other)                     # 다른 회의는 따로 센다
        self.assertEqual(sorted(MeetingFile.objects.values_list('name', flat=True)), ['a.pdf', 'c.pdf'])
        self.upload('..\\..\\secret/이름.pdf')                                       # 경로가 섞인 이름은 파일 이름만 남긴다
        self.assertTrue(MeetingFile.objects.filter(name='이름.pdf').exists())

    def test_delete_permission(self):
        self.client.force_login(self.kim)
        self.upload()
        item = MeetingFile.objects.get()
        path = item.file.path
        delete = reverse('material:meeting_file_delete', args=[item.pk])
        self.client.force_login(self.lee)                                           # 올린 사람도 작성자도 아니다
        self.client.post(delete)
        self.assertTrue(MeetingFile.objects.filter(pk=item.pk).exists())
        self.assertNotIn(delete, self.client.get(reverse('material:meeting_detail', args=[self.meeting.pk])).content.decode())
        self.client.force_login(self.writer)                                        # 회의 작성자
        self.client.post(delete)
        self.assertFalse(MeetingFile.objects.exists())
        self.assertFalse(os.path.exists(path))                                      # 디스크에서도 지운다

    def test_edit_form_attaches_and_removes(self):
        self.client.force_login(self.writer)
        self.upload('옛 자료.pdf')
        old = MeetingFile.objects.get()
        self.assertIn('옛 자료.pdf', self.client.get(reverse('material:meeting_edit', args=[self.meeting.pk])).content.decode())
        self.client.post(reverse('material:meeting_edit', args=[self.meeting.pk]), {
            'title': '주간 회의', 'status': 'PLANNED', 'remove_files': [old.pk],
            'files': [SimpleUploadedFile('새 자료.xlsx', b'PK12'), SimpleUploadedFile('도면.dwg', b'AC1027')]})
        self.assertEqual(sorted(self.meeting.files.values_list('name', flat=True)), ['도면.dwg', '새 자료.xlsx'])
        created = self.client.post(reverse('material:meeting_new'), {
            'title': '새 회의', 'status': 'PLANNED', 'files': [SimpleUploadedFile('안건.pdf', b'%PDF')]})
        self.assertEqual(Meeting.objects.get(title='새 회의').files.get().name, '안건.pdf')
        self.assertEqual(created.status_code, 302)

    def test_deleting_meeting_removes_files(self):
        self.client.force_login(self.writer)
        self.upload()
        path = MeetingFile.objects.get().file.path
        self.client.post(reverse('material:meeting_delete', args=[self.meeting.pk]))
        self.assertFalse(MeetingFile.objects.exists())
        self.assertFalse(os.path.exists(path))

    def test_guest_gets_only_that_meetings_files(self):
        self.client.force_login(self.writer)
        self.upload('공유 자료.pdf')
        self.upload('내부 자료.pdf', meeting=self.other)
        self.client.post(reverse('material:meeting_guest_reset', args=[self.meeting.pk]))
        self.meeting.refresh_from_db()
        key = self.meeting.guest_key
        mine, theirs = self.meeting.files.get(), self.other.files.get()
        self.client.logout()
        page = self.client.get(reverse('material:meeting_guest_view', args=[key])).content.decode()
        self.assertIn('공유 자료.pdf', page)
        self.assertNotIn('내부 자료.pdf', page)
        self.assertNotIn(reverse('material:meeting_file', args=[mine.pk]), page)     # 내부용 주소는 보이지 않는다
        self.assertEqual(self.client.get(reverse('material:meeting_guest_file', args=[key, mine.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_file', args=[key, theirs.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_file', args=['wrong-key', mine.pk])).status_code, 404)
        self.assertIn('공유 자료.pdf', self.client.get(reverse('material:meeting_guest_print', args=[key])).content.decode())
        Meeting.objects.filter(pk=self.meeting.pk).update(meeting_at=timezone.now() - timedelta(days=400))
        self.assertEqual(self.client.get(reverse('material:meeting_guest_file', args=[key, mine.pk])).status_code, 200)   # 링크는 기한 없이 열려 있다
