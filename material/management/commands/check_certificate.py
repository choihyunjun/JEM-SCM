"""사이트 인증서(https)의 남은 기간을 확인해, 얼마 남지 않았거나 인증서에 문제가 있으면 메일로 알린다.

인증서는 서버가 알아서 갱신한다(만료 30일 전쯤). 이 명령은 그 자동 갱신이 실패했을 때 사람이 알 수 있게 하려는 것이다.
하루에 한 번 돌린다. 문제가 풀릴 때까지 매일 메일이 간다.

    python manage.py check_certificate --host 주소 --to 받는사람 [--days 20] [--test]
"""
import socket
import ssl
from datetime import datetime, timezone

from django.core.mail import send_mail
from django.core.management.base import BaseCommand


def days_left(host, port=443, timeout=10):
    """그 주소가 지금 내주는 인증서의 남은 날 수. 인증서가 만료됐거나 잘못됐으면 ssl 오류가 난다."""
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname=host) as conn:
            expires = ssl.cert_time_to_seconds(conn.getpeercert()['notAfter'])
    return int((expires - datetime.now(timezone.utc).timestamp()) // 86400)


class Command(BaseCommand):
    help = '사이트 인증서의 남은 기간을 확인해 얼마 남지 않았으면 메일로 알린다'

    def add_arguments(self, parser):
        parser.add_argument('--host', required=True, help='확인할 주소 (예: example.com)')
        parser.add_argument('--to', required=True, help='알림을 받을 메일 주소 (쉼표로 여러 개)')
        parser.add_argument('--days', type=int, default=20, help='남은 날이 이보다 적으면 알린다 (기본 20)')
        parser.add_argument('--test', action='store_true', help='문제가 없어도 지금 상태를 메일로 보낸다 (메일이 가는지 시험)')

    def handle(self, *args, **options):
        host, limit = options['host'], options['days']
        to = [address.strip() for address in options['to'].split(',') if address.strip()]
        problem = None
        try:
            left = days_left(host)
            state = f'{host} 인증서가 {left}일 남았습니다.'
            if left < limit:
                problem = f'{state} 자동 갱신이 되지 않고 있습니다.'
        except ssl.SSLError as error:
            state = problem = f'{host} 인증서에 문제가 있습니다(만료 등): {error}'
        except OSError as error:
            state = problem = f'{host} 인증서를 확인하지 못했습니다(접속 실패): {error}'

        self.stdout.write(f'{datetime.now():%Y-%m-%d %H:%M} {state}')
        if problem:
            send_mail(f'[JEM SCM] 인증서 확인 필요 - {host}',
                      f'{problem}\n\n서버에서 "certbot renew"를 실행해 오류 내용을 확인해 주세요.\n만료되면 사이트에 접속할 수 없습니다.', None, to)
            self.stdout.write(f'알림 메일을 보냈습니다: {", ".join(to)}')
        elif options['test']:
            send_mail(f'[JEM SCM] 인증서 알림 시험 - {host}', f'{state}\n\n시험 메일입니다. 남은 기간이 {limit}일보다 적어지면 이 주소로 알림이 갑니다.', None, to)
            self.stdout.write(f'시험 메일을 보냈습니다: {", ".join(to)}')
