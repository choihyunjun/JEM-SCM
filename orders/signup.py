"""계정 신청: 직원이 로그인 화면에서 신청하고, 관리자가 승인해야 계정이 생긴다.

- 신청만으로는 로그인할 수 없다. 승인 때 계정을 만들고 권한 묶음(직원/관리자)은 관리자가 정한다.
- 협력사 계정은 여기서 받지 않는다. 지금처럼 관리자가 사용자 관리에서 만든다.
- 신청 화면은 로그인 없이 열리므로, 같은 곳에서 잇달아 들어오는 신청은 막는다.
"""
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import SignupRequest, UserProfile

logger = logging.getLogger(__name__)

USERNAME = re.compile(r'^[A-Za-z0-9_.-]{4,30}$')
PER_HOUR = 5                       # 같은 곳(IP)에서 한 시간에 받을 신청 수
APPROVE_ROLES = (UserProfile.ROLE_STAFF, UserProfile.ROLE_ADMIN)
# 신청 화면에서 고르는 부서. 목록에 없는 부서는 신청하는 사람이 직접 적을 수 있다.
DEPARTMENTS = ('회계자금팀', '인사총무팀', '영업팀', '기술연구소', '품질개발팀', '품질관리팀', '금형팀', '관리팀', '생산기획팀',
               '생산1팀', '생산2팀', '성형팀', 'SMT조립팀', 'PRESS팀')


def client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    return (forwarded.split(',')[0].strip() if forwarded else request.META.get('REMOTE_ADDR')) or None


def is_account_admin(user):
    """사용자 관리 화면과 같은 기준: 최고 관리자이거나 '관리자' 그룹."""
    profile = getattr(user, 'profile', None)
    return bool(user.is_authenticated and (user.is_superuser or (profile and profile.role == UserProfile.ROLE_ADMIN)))


def _mail(subject, text, to):
    to = [address for address in to if address]
    if not to:
        return
    try:
        send_mail(subject, text, settings.DEFAULT_FROM_EMAIL, to, fail_silently=False)
    except Exception:
        logger.exception('계정 신청 메일 발송 실패: %s', subject)


def _admin_emails():
    people = User.objects.filter(is_active=True).exclude(email='').select_related('profile')
    return sorted({u.email for u in people if is_account_admin(u)})


# ── 신청 ──
def signup(request):
    values = {name: '' for name in ('username', 'name', 'employee_no', 'department', 'position', 'email')}
    errors = {}
    if request.method == 'POST':
        for name in values:
            values[name] = request.POST.get(name, '').strip()
        password, again = request.POST.get('password', ''), request.POST.get('password2', '')
        if request.POST.get('website'):                       # 사람은 보지 못하는 칸: 자동 프로그램이 채우면 조용히 버린다
            return redirect('signup_done')

        username = values['username']
        if not USERNAME.match(username):
            errors['username'] = '아이디는 영문·숫자 4~30자로 적어 주세요.'
        elif (User.objects.filter(username__iexact=username).exists()
              or SignupRequest.objects.filter(username__iexact=username, status=SignupRequest.PENDING).exists()):
            errors['username'] = '이미 쓰고 있거나 신청 중인 아이디입니다.'
        if not values['name']:
            errors['name'] = '이름을 적어 주세요.'
        if not values['department']:
            errors['department'] = '부서를 골라 주세요.'
        try:
            validate_email(values['email'])
        except ValidationError:
            errors['email'] = '메일 주소를 확인해 주세요.'
        if password != again:
            errors['password2'] = '비밀번호가 서로 다릅니다.'
        else:
            try:
                validate_password(password, user=User(username=username, email=values['email'], first_name=values['name']))
            except ValidationError as problem:
                errors['password'] = ' '.join(problem.messages)

        ip = client_ip(request)
        if not errors and ip and SignupRequest.objects.filter(
                ip=ip, created_at__gte=timezone.now() - timedelta(hours=1)).count() >= PER_HOUR:
            errors['form'] = '신청이 너무 많이 들어왔습니다. 잠시 뒤에 다시 해 주세요.'

        if not errors:
            made = SignupRequest.objects.create(
                username=username, password=make_password(password), name=values['name'][:50],
                employee_no=values['employee_no'][:30], department=values['department'][:50],
                position=values['position'][:30], email=values['email'], ip=ip)
            link = request.build_absolute_uri(reverse('signup_requests'))
            _mail('[JEM] 계정 신청이 들어왔습니다',
                  f'{made.name} ({made.department}) 님이 계정을 신청했습니다.\n아이디: {made.username}\n\n승인·반려: {link}', _admin_emails())
            return redirect('signup_done')
    return render(request, 'registration/signup.html', {'values': values, 'errors': errors, 'departments': DEPARTMENTS})


def signup_done(request):
    return render(request, 'registration/signup_done.html')


# ── 로그인: 승인을 기다리는 사람이 로그인하면 "틀렸습니다" 대신 대기 중임을 알린다 ──
class LoginForm(AuthenticationForm):
    pending = False

    def clean(self):
        try:
            return super().clean()
        except ValidationError:
            username, password = self.cleaned_data.get('username'), self.cleaned_data.get('password')
            waiting = SignupRequest.objects.filter(username__iexact=username or '', status=SignupRequest.PENDING).first()
            if waiting and password and check_password(password, waiting.password):   # 비밀번호가 맞을 때만 알려 준다
                self.pending = True
            raise


# ── 관리자: 신청 목록, 승인·반려 ──
@login_required
def signup_requests(request):
    if not is_account_admin(request.user):
        messages.error(request, '계정 신청 메뉴에 접근할 수 없습니다.')
        return redirect('home')
    show = request.GET.get('show', SignupRequest.PENDING)
    if show not in (SignupRequest.PENDING, SignupRequest.APPROVED, SignupRequest.REJECTED):
        show = SignupRequest.PENDING
    rows = SignupRequest.objects.filter(status=show).select_related('decided_by', 'decided_by__profile')[:300]
    return render(request, 'signup_requests.html', {
        'rows': rows, 'show': show,
        'pending_count': SignupRequest.objects.filter(status=SignupRequest.PENDING).count(),
        'role_choices': [(value, label) for value, label in UserProfile.ROLE_CHOICES if value in APPROVE_ROLES],
    })


@login_required
@require_POST
def signup_decide(request, pk):
    if not is_account_admin(request.user):
        messages.error(request, '권한이 없습니다.')
        return redirect('home')
    action = request.POST.get('action')
    login_link = request.build_absolute_uri(reverse('login'))
    with transaction.atomic():
        asked = get_object_or_404(SignupRequest.objects.select_for_update(), pk=pk)
        if asked.status != SignupRequest.PENDING:
            messages.error(request, '이미 처리한 신청입니다.')
            return redirect('signup_requests')
        if action == 'approve':
            role = request.POST.get('role')
            if role not in APPROVE_ROLES:
                messages.error(request, '권한 묶음을 골라 주세요.')
                return redirect('signup_requests')
            if User.objects.filter(username__iexact=asked.username).exists():
                messages.error(request, f'"{asked.username}" 아이디를 이미 다른 계정이 쓰고 있습니다. 반려하고 다른 아이디로 다시 신청받아 주세요.')
                return redirect('signup_requests')
            user = User(username=asked.username, email=asked.email, password=asked.password)   # 신청 때 암호화해 둔 비밀번호를 그대로 옮긴다
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.display_name, profile.department = asked.name, asked.department
            profile.position, profile.employee_no = asked.position or None, asked.employee_no or None
            profile.role = role
            profile.reset_to_role_defaults()
            profile.account_type = 'INTERNAL'
            profile.save()
            asked.status, asked.user = SignupRequest.APPROVED, user
        elif action == 'reject':
            asked.status = SignupRequest.REJECTED
            asked.reject_reason = request.POST.get('reason', '').strip()[:200]
        else:
            messages.error(request, '알 수 없는 요청입니다.')
            return redirect('signup_requests')
        asked.password = ''                                   # 처리한 뒤에는 비밀번호를 신청서에 남기지 않는다
        asked.decided_at, asked.decided_by = timezone.now(), request.user
        asked.save()

    if asked.status == SignupRequest.APPROVED:
        _mail('[JEM] 계정 신청이 승인되었습니다',
              f'{asked.name} 님, 신청하신 계정({asked.username})이 승인되었습니다.\n신청 때 정한 비밀번호로 로그인해 주세요.\n\n{login_link}', [asked.email])
        messages.success(request, f'"{asked.username}" 계정을 만들었습니다. 세부 메뉴 권한은 권한 관리에서 조정할 수 있습니다.')
    else:
        reason = f'\n사유: {asked.reject_reason}' if asked.reject_reason else ''
        _mail('[JEM] 계정 신청이 반려되었습니다',
              f'{asked.name} 님, 신청하신 계정({asked.username})이 반려되었습니다.{reason}\n\n문의는 관리자에게 해 주세요.', [asked.email])
        messages.success(request, f'"{asked.username}" 신청을 반려했습니다.')
    return redirect('signup_requests')
