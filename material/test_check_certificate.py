"""인증서 남은 기간 알림(check_certificate): 얼마 남지 않았거나 문제가 있을 때만 메일이 간다."""
import ssl
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings

LOOKUP = 'material.management.commands.check_certificate.days_left'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class CheckCertificateTests(TestCase):
    def run_check(self, *extra):
        out = StringIO()
        call_command('check_certificate', '--host', 'example.com', '--to', 'a@example.com, b@example.com', *extra, stdout=out)
        return out.getvalue()

    def test_no_mail_while_plenty_of_days_remain(self):
        with mock.patch(LOOKUP, return_value=60):
            self.assertIn('60일 남았습니다', self.run_check())
        self.assertEqual(len(mail.outbox), 0)

    def test_mail_when_few_days_remain(self):
        with mock.patch(LOOKUP, return_value=19):
            self.run_check()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['a@example.com', 'b@example.com'])
        self.assertIn('19일', mail.outbox[0].body)
        with mock.patch(LOOKUP, return_value=19):
            self.run_check('--days', '10')                                    # 기준을 낮추면 알리지 않는다
        self.assertEqual(len(mail.outbox), 1)

    def test_mail_when_the_certificate_is_broken_or_unreachable(self):
        for error in (ssl.SSLError('certificate has expired'), OSError('timed out')):
            with mock.patch(LOOKUP, side_effect=error):
                self.run_check()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('certificate has expired', mail.outbox[0].body)
        self.assertIn('접속 실패', mail.outbox[1].body)

    def test_test_option_sends_the_current_state(self):
        with mock.patch(LOOKUP, return_value=60):
            self.run_check('--test')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('시험', mail.outbox[0].subject)
