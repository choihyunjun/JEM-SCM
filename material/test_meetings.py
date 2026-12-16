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
from .models import Meeting, MeetingComment, MeetingFile, MeetingImage, MeetingTask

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
        for part in ('id="mtTopics"', 'id="mtDecisions"', 'id="mtTasks"', 'mtDraftBar', 'id="mtMailInput"'):   # 회의록 칸, 임시 저장 알림 줄, 메일 주소 칸
            self.assertIn(part, form.content.decode())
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
        self.save(pk=meeting.pk, status='DONE', body='<h2>결정</h2><p style="color: #ff0000">납기 <b>12/24</b></p>')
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
        self.assertEqual(response.context['rows']['topics'], [{'title': '남아야 하는 안건', 'notes': ''}])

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
        for text in ('LOGO.png', '회의록', '작성', '검토', '승인', '주간 생산 회의', '2층 회의실', '김참석', '이참석', '결정 사항'):
            self.assertIn(text, page)
        self.assertNotIn('사전 의견입니다', page)
        with_comments = self.client.get(reverse('material:meeting_print', args=[meeting.pk]) + '?comments=1').content.decode()
        self.assertIn('사전 의견입니다', with_comments)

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
class MeetingRowTests(TestCase):
    """회의록 칸: 안건별 논의·결정 사항·할 일, 완료 표시, 내 할 일."""

    def setUp(self):
        self.writer = person('writer', name='김작성')
        self.kim = person('kim', name='김담당')
        self.lee = person('lee', name='이참석')
        self.client.force_login(self.writer)
        self.today = timezone.localdate()

    def save(self, rows, pk=None):
        url = reverse('material:meeting_edit', args=[pk]) if pk else reverse('material:meeting_new')
        return self.client.post(url, {'title': '주간 회의', 'meeting_at': '2026-12-20T10:00', 'status': 'PLANNED', 'body': '',
                                      'attendees': [self.kim.pk], 'rows': json.dumps(rows)})

    def rows(self, **over):
        rows = {'guests': [{'company': '경신', 'name': '홍길동', 'title': '부장'}, {'company': '', 'name': '', 'title': '직책만'},
                           {'company': '', 'name': '박외부', 'title': ''}],
                'topics': [{'title': '납기 점검', 'notes': '12월 물량 확인'}, {'title': '', 'notes': ''}, {'title': '불량 대책', 'notes': ''}],
                'decisions': ['납기는 12/24로 한다', '  '],
                'tasks': [{'id': None, 'text': '납기표 보내기', 'assignee_id': self.kim.pk, 'assignee_name': '아무 이름',
                           'due': (self.today - timedelta(days=1)).isoformat(), 'done': False},
                          {'id': None, 'text': '협력사 연락', 'assignee_id': None, 'assignee_name': '홍길동(협력사)', 'due': '날짜 아님', 'done': True},
                          {'id': None, 'text': '', 'assignee_id': self.kim.pk, 'assignee_name': '', 'due': '', 'done': False}]}
        rows.update(over)
        return rows

    def test_rows_are_saved_and_shown(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        self.assertEqual(meeting.agenda, '납기 점검\n불량 대책')                # 소집 메일에 들어갈 안건 글은 안건 제목으로 만든다
        self.assertEqual([(t.title, t.notes) for t in meeting.topics.all()], [('납기 점검', '12월 물량 확인'), ('불량 대책', '')])
        self.assertEqual([d.text for d in meeting.decisions.all()], ['납기는 12/24로 한다'])
        first, second = meeting.tasks.all()                                    # 빈 줄은 버린다
        self.assertEqual((first.assignee, first.assignee_name, first.done), (self.kim, '김담당', False))   # 이름은 직원 이름으로 맞춘다
        self.assertEqual((second.assignee, second.assignee_name, second.due_date, second.done), (None, '홍길동(협력사)', None, True))
        self.assertEqual(second.done_by, self.writer)
        page = self.client.get(reverse('material:meeting_detail', args=[meeting.pk])).content.decode()
        self.assertEqual(meeting.other_attendees, '홍길동 부장 (경신), 박외부')       # 소속도 이름도 없는 줄은 버린다
        self.assertEqual([(g.company, g.name, g.title) for g in meeting.guests.all()], [('경신', '홍길동', '부장'), ('', '박외부', '')])
        form = self.client.get(reverse('material:meeting_edit', args=[meeting.pk]))
        self.assertEqual(form.context['rows']['guests'][0], {'company': '경신', 'name': '홍길동', 'title': '부장'})
        self.assertIn('id="mtGuests"', form.content.decode())
        for text in ('납기 점검', '12월 물량 확인', '납기는 12/24로 한다', '납기표 보내기', '김담당', '기한 지남', '1 / 2 완료', '홍길동 부장 (경신)'):
            self.assertIn(text, page)
        printed = self.client.get(reverse('material:meeting_print', args=[meeting.pk])).content.decode()
        for text in ('안건 및 논의 내용', '결정 사항', '납기표 보내기', '홍길동(협력사)', '홍길동 부장 (경신), 박외부'):
            self.assertIn(text, printed)
        self.assertIn('1/2', self.client.get(reverse('material:meeting_list')).content.decode())
        self.assertIn('주간 회의', self.client.get(reverse('material:meeting_list') + '?q=물량').content.decode())

    def test_saving_again_keeps_who_finished_a_task_and_removes_deleted_rows(self):
        self.save(self.rows())
        meeting = Meeting.objects.get()
        done = meeting.tasks.get(text='협력사 연락')
        stamp = done.done_at
        kept = {'id': done.pk, 'text': '협력사 연락 (수정)', 'assignee_id': None, 'assignee_name': '', 'due': '', 'done': True}
        self.client.force_login(person('boss', is_superuser=True))
        self.save(self.rows(tasks=[kept], decisions=[]), pk=meeting.pk)
        task = MeetingTask.objects.get()
        self.assertEqual((task.pk, task.text, task.done_at, task.done_by), (done.pk, '협력사 연락 (수정)', stamp, self.writer))
        self.assertFalse(meeting.decisions.exists())

    def test_assignee_or_writer_marks_done_and_others_cannot(self):
        self.save(self.rows())
        task = MeetingTask.objects.get(text='납기표 보내기')
        toggle = reverse('material:meeting_task_toggle', args=[task.pk])
        self.client.force_login(self.lee)                                      # 담당자도 작성자도 아니다
        self.client.post(toggle)
        task.refresh_from_db()
        self.assertFalse(task.done)
        self.client.force_login(self.kim)
        mine = self.client.get(reverse('material:meeting_my_tasks')).content.decode()
        self.assertIn('납기표 보내기', mine)
        self.assertIn('기한 지남', mine)
        self.assertNotIn('협력사 연락', mine)                                    # 내게 맡겨진 것만 나온다
        response = self.client.post(toggle, {'next': reverse('material:meeting_my_tasks')})
        self.assertRedirects(response, reverse('material:meeting_my_tasks'))
        task.refresh_from_db()
        self.assertEqual((task.done, task.done_by), (True, self.kim))
        self.assertNotIn('납기표 보내기', self.client.get(reverse('material:meeting_my_tasks')).content.decode())
        self.assertIn('납기표 보내기', self.client.get(reverse('material:meeting_my_tasks') + '?show=done').content.decode())
        self.client.post(toggle, {'next': 'https://evil.example/'})            # 바깥 주소로는 보내지 않는다
        task.refresh_from_db()
        self.assertFalse(task.done)

    def test_broken_rows_do_not_break_saving(self):
        for raw in ('아무 글', '[1, 2]', json.dumps({'topics': 'x', 'decisions': [{'a': 1}], 'tasks': [3, {'text': 5}]})):
            url = reverse('material:meeting_new')
            self.assertEqual(self.client.post(url, {'title': '깨진 값', 'status': 'PLANNED', 'rows': raw}).status_code, 302)
        self.assertEqual(Meeting.objects.count(), 3)
        self.assertEqual(MeetingTask.objects.count(), 1)                       # {'text': 5}는 글 '5'로 받아 준다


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
        for text in ('협력사 납기 회의', '본문 내용', '의견 남기기', self.url('meeting_guest_print')):
            self.assertIn(text, page)
        for hidden in ('고치기', '지우기', '소집 메일', '회의 관리', 'href="' + reverse('material:meeting_list') + '"', '보면 안 되는 회의'):
            self.assertNotIn(hidden, page)
        self.assertEqual(self.client.get(self.url('meeting_guest_print')).status_code, 200)
        # 열쇠 없이는 아무것도 열리지 않는다
        for closed in (reverse('material:meeting_detail', args=[self.meeting.pk]), reverse('material:meeting_detail', args=[self.secret.pk]),
                       reverse('material:meeting_list'), reverse('material:meeting_print', args=[self.meeting.pk])):
            self.assertEqual(self.client.get(closed).status_code, 302)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_view', args=['x' * 43])).status_code, 404)
        self.assertEqual(self.client.get(reverse('material:meeting_guest_view', args=[''.join(reversed(self.key))])).status_code, 404)

    def test_staff_who_are_logged_in_go_to_the_normal_screen(self):
        self.client.force_login(self.other)
        self.assertRedirects(self.client.get(self.url('meeting_guest')), reverse('material:meeting_detail', args=[self.meeting.pk]))

    def test_guest_comment_needs_a_name_and_the_writer_can_delete_it(self):
        self.client.post(self.url('meeting_guest_comment'), {'name': '', 'text': '이름 없는 의견'})
        self.assertFalse(MeetingComment.objects.exists())
        self.client.post(self.url('meeting_guest_comment'), {'name': '홍길동 (경신)', 'text': '납기 가능합니다'})
        comment = MeetingComment.objects.get()
        self.assertEqual((comment.author, comment.guest_name, comment.meeting), (None, '홍길동 (경신)', self.meeting))
        self.assertIn('홍길동 (경신) (비회원)', self.client.get(self.url('meeting_guest_view')).content.decode())
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))            # 비회원은 지우지 못한다
        self.assertTrue(MeetingComment.objects.exists())
        self.client.force_login(self.other)
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))            # 다른 직원도 못 지운다
        self.assertTrue(MeetingComment.objects.exists())
        self.client.force_login(self.writer)
        self.assertIn('홍길동 (경신) (비회원)', self.client.get(reverse('material:meeting_detail', args=[self.meeting.pk])).content.decode())
        self.client.post(reverse('material:meeting_comment_delete', args=[comment.pk]))
        self.assertFalse(MeetingComment.objects.exists())

    def test_too_many_guest_comments_are_held_back(self):
        MeetingComment.objects.bulk_create([MeetingComment(meeting=self.meeting, guest_name='x', text=str(n)) for n in range(20)])
        self.client.post(self.url('meeting_guest_comment'), {'name': '또', 'text': '스물한 번째'})
        self.assertEqual(MeetingComment.objects.count(), 20)

    def test_link_closes_after_the_period_and_when_remade(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(meeting_at=timezone.now() - timedelta(days=15))
        self.assertEqual(self.client.get(self.url('meeting_guest_view')).status_code, 404)
        self.assertEqual(self.client.post(self.url('meeting_guest_comment'), {'name': '홍', 'text': '늦은 의견'}).status_code, 404)
        Meeting.objects.filter(pk=self.meeting.pk).update(meeting_at=timezone.now())
        self.assertEqual(self.client.get(self.url('meeting_guest_view')).status_code, 200)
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
        self.other = Meeting.objects.create(title='다른 회의', author=self.writer)

    def upload(self, name='자료 1.pdf', data=b'%PDF-1.4 abc', meeting=None):
        meeting = meeting or self.meeting
        return self.client.post(reverse('material:meeting_file_upload', args=[meeting.pk]), {'files': [SimpleUploadedFile(name, data)]})

    def test_upload_and_download(self):
        self.client.force_login(self.kim)                                          # 작성자가 아니어도 내부 직원이면 올린다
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
        Meeting.objects.filter(pk=self.meeting.pk).update(meeting_at=timezone.now() - timedelta(days=30))
        self.assertEqual(self.client.get(reverse('material:meeting_guest_file', args=[key, mine.pk])).status_code, 404)   # 기간이 지나면 닫힌다
