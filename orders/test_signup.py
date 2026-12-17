"""계정 신청: 직원이 신청 → 관리자 승인 후에만 로그인, 반려, 중복·남용 막기, 관리자 전용."""
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import SignupRequest, UserProfile

GOOD = 'Wkdrn!2718x'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SignupTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        self.staff = User.objects.create_user('worker', password='x')

    def apply(self, **over):
        data = {'username': 'newbie', 'password': GOOD, 'password2': GOOD, 'name': '김신입', 'employee_no': '',
                'department': '생산기획팀', 'position': '사원', 'email': 'newbie@example.com'}
        data.update(over)
        return self.client.post(reverse('signup'), data)

    def test_login_page_links_to_the_request_form(self):
        self.assertIn(reverse('signup'), self.client.get(reverse('login')).content.decode())
        self.assertEqual(self.client.get(reverse('signup')).status_code, 200)

    def test_department_is_picked_from_the_team_list(self):
        page = self.client.get(reverse('signup')).content.decode()
        for team in ('생산1팀', '생산2팀', '성형팀', 'SMT조립팀', 'PRESS팀', '회계자금팀', '인사총무팀', '영업팀', '기술연구소', '품질개발팀', '금형팀'):
            self.assertIn(f'data-name="{team}"', page)
        self.assertNotIn('data-name="관리팀"', page)
        self.assertNotIn('PRESS직접', page)                                    # 팀으로 끝나는 것만 싣는다
        self.apply(department='새로 생긴 부서')                                # 목록에 없으면 직접 적은 이름으로 받는다
        self.assertEqual(SignupRequest.objects.get().department, '새로 생긴 부서')
        again = self.client.post(reverse('signup'), {'username': 'other', 'department': ''}).content.decode()
        self.assertIn('부서를 골라 주세요.', again)

    def test_request_cannot_log_in_until_approved(self):
        self.assertRedirects(self.apply(), reverse('signup_done'))
        asked = SignupRequest.objects.get()
        self.assertEqual((asked.status, asked.name, asked.department), ('PENDING', '김신입', '생산기획팀'))
        self.assertNotEqual(asked.password, GOOD)                             # 비밀번호는 암호화해서만 둔다
        self.assertFalse(User.objects.filter(username='newbie').exists())    # 승인 전에는 계정이 없다
        self.assertEqual(mail.outbox[0].to, ['boss@example.com'])            # 관리자에게 알린다
        tried = self.client.post(reverse('login'), {'username': 'newbie', 'password': GOOD})
        self.assertEqual(tried.status_code, 200)
        self.assertIn('아직 승인되지 않았습니다', tried.content.decode())
        wrong = self.client.post(reverse('login'), {'username': 'newbie', 'password': 'wrong-pass'}).content.decode()
        self.assertNotIn('아직 승인되지 않았습니다', wrong)                      # 비밀번호가 틀리면 신청 여부를 알려 주지 않는다

        self.client.force_login(self.boss)
        listing = self.client.get(reverse('signup_requests')).content.decode()
        self.assertIn('김신입', listing)
        self.assertIn('badge', self.client.get(reverse('user_manage')).content.decode())
        self.client.post(reverse('signup_decide', args=[asked.pk]), {'action': 'approve', 'role': 'STAFF'})
        user = User.objects.get(username='newbie')
        profile = user.profile
        self.assertEqual((user.email, profile.display_name, profile.department, profile.position), ('newbie@example.com', '김신입', '생산기획팀', '사원'))
        self.assertEqual((profile.role, profile.account_type, user.is_superuser), ('STAFF', 'INTERNAL', False))
        asked.refresh_from_db()
        self.assertEqual((asked.status, asked.password, asked.user, asked.decided_by), ('APPROVED', '', user, self.boss))
        self.assertEqual(mail.outbox[-1].to, ['newbie@example.com'])
        self.assertIn('승인', mail.outbox[-1].subject)
        self.client.logout()
        self.assertTrue(self.client.login(username='newbie', password=GOOD))  # 신청 때 정한 비밀번호로 들어간다

    def test_reject_keeps_the_reason_and_makes_no_account(self):
        self.apply()
        asked = SignupRequest.objects.get()
        self.client.force_login(self.boss)
        self.client.post(reverse('signup_decide', args=[asked.pk]), {'action': 'reject', 'reason': '부서 확인 필요'})
        asked.refresh_from_db()
        self.assertEqual((asked.status, asked.reject_reason, asked.password), ('REJECTED', '부서 확인 필요', ''))
        self.assertFalse(User.objects.filter(username='newbie').exists())
        self.assertIn('부서 확인 필요', mail.outbox[-1].body)
        self.client.post(reverse('signup_decide', args=[asked.pk]), {'action': 'approve', 'role': 'STAFF'})   # 이미 처리한 것은 다시 못 한다
        self.assertFalse(User.objects.filter(username='newbie').exists())
        self.client.logout()
        self.assertRedirects(self.apply(), reverse('signup_done'))           # 반려된 아이디로는 다시 신청할 수 있다

    def test_bad_requests_are_refused_with_what_was_typed_kept(self):
        for over, key in (({'username': 'worker'}, 'username'), ({'username': 'ab'}, 'username'), ({'username': '한글아이디'}, 'username'),
                          ({'password2': 'different'}, 'password2'), ({'password': '1234', 'password2': '1234'}, 'password'),
                          ({'name': ''}, 'name'), ({'department': ''}, 'department'), ({'email': 'not-mail'}, 'email')):
            response = self.apply(**over)
            self.assertEqual(response.status_code, 200, over)
            self.assertIn(key, response.context['errors'], over)
            self.assertEqual(response.context['values']['position'], '사원')
        self.assertFalse(SignupRequest.objects.exists())
        self.apply()
        self.assertIn('username', self.apply().context['errors'])            # 신청 중인 아이디로 또 신청할 수 없다
        self.assertEqual(SignupRequest.objects.count(), 1)

    def test_floods_and_bots_are_dropped(self):
        for n in range(5):
            self.assertRedirects(self.apply(username=f'person{n}', email=f'p{n}@example.com'), reverse('signup_done'))
        blocked = self.apply(username='person9')
        self.assertIn('form', blocked.context['errors'])                     # 같은 곳에서 한 시간에 다섯 건까지
        self.assertEqual(SignupRequest.objects.count(), 5)
        self.assertRedirects(self.apply(username='robot1', website='http://spam'), reverse('signup_done'))
        self.assertFalse(SignupRequest.objects.filter(username='robot1').exists())   # 숨은 칸을 채운 신청은 버린다

    def test_only_account_admins_can_see_or_decide(self):
        self.apply()
        asked = SignupRequest.objects.get()
        for visitor in (None, self.staff):
            if visitor:
                self.client.force_login(visitor)
            self.assertEqual(self.client.get(reverse('signup_requests')).status_code, 302)
            self.client.post(reverse('signup_decide', args=[asked.pk]), {'action': 'approve', 'role': 'ADMIN'})
            self.assertFalse(User.objects.filter(username='newbie').exists())
        profile = self.staff.profile
        profile.role = UserProfile.ROLE_ADMIN
        profile.save()
        self.assertEqual(self.client.get(reverse('signup_requests')).status_code, 200)
        self.client.post(reverse('signup_decide', args=[asked.pk]), {'action': 'approve', 'role': 'VENDOR'})   # 협력사 묶음으로는 승인하지 못한다
        self.assertFalse(User.objects.filter(username='newbie').exists())

    def test_username_taken_meanwhile_is_not_overwritten(self):
        self.apply()
        asked = SignupRequest.objects.get()
        User.objects.create_user('Newbie', password='x')                     # 그 사이 관리자가 같은 아이디를 직접 만들었다
        self.client.force_login(self.boss)
        self.client.post(reverse('signup_decide', args=[asked.pk]), {'action': 'approve', 'role': 'STAFF'})
        asked.refresh_from_db()
        self.assertEqual(asked.status, 'PENDING')
        self.assertEqual(User.objects.filter(username__iexact='newbie').count(), 1)
