"""ERP 마스터 동기화(거래처·품목·업체 연결·BOM)의 실행 기록과 자동 실행.

- 실행 기록: 언제, 누가(자동/사람), 몇 건을 처리했는지 MasterSyncRun에 남긴다.
  예전에는 결과 안내 문구만 한 번 뜨고 사라져 마지막 동기화 시점을 알 수 없었다.
- 자동 실행: 거래처·품목·BOM은 화면 단추로만 돌았다(2026-12-03 확인). 매일 새벽 cron이
  `manage.py sync_erp_master`로 돌린다.
- BOM 자동 갱신은 화면의 [전체 동기화]와 방식이 다르다. 화면의 것(erp_api.sync_all_bom)은 BOM을 전부 지운 뒤
  다시 받기 때문에, 도중에 ERP가 끊기면 받지 못한 BOM이 사라진다. 자동 실행은 지우지 않고 모품마다 ERP 조회가
  성공했을 때만 그 모품의 BOM을 바꾼다. ERP가 응답하지 않으면 있던 BOM을 그대로 둔다.
"""
from django.utils import timezone

from .models import MasterSyncRun

VENDORS, ITEMS, LINK_VENDORS, BOM = 'vendors', 'items', 'link_vendors', 'bom'
MANUAL, AUTO = 'manual', 'auto'
NO_BOM = 'ERP에 BOM 데이터 없음'       # erp_api.sync_single_bom이 돌려주는 문구
STOP_AFTER_FAILURES = 20               # ERP 조회가 연달아 이만큼 실패하면 ERP 장애로 보고 멈춘다

# 화면에 보여 줄 (요약 키, 이름)
LABELS = {
    VENDORS: (('created', '신규'), ('updated', '갱신')),
    ITEMS: (('created', '신규'), ('updated', '갱신')),
    LINK_VENDORS: (('updated', '연결'),),
    BOM: (('synced', '갱신'), ('errors', '오류')),
}


def count_summary(result):
    """sync_erp_vendors / sync_erp_items 결과."""
    errors = result.get('errors') or []
    summary = {key: int(result.get(key) or 0) for key in ('total', 'created', 'updated', 'skipped')}
    return summary, (str(errors[0]) if errors and not summary['total'] else '')


def link_summary(result):
    """link_vendor_by_incoming 결과."""
    errors = result.get('errors') or []
    summary = {key: int(result.get(key) or 0) for key in ('total_headers', 'matched', 'updated', 'skipped_no_vendor')}
    return summary, (str(errors[0]) if errors and not summary['total_headers'] else '')


def bom_summary(result):
    """(성공, 건너뜀, 오류 수, 오류 목록)"""
    synced, skipped, errors, error_list = result
    summary = {'synced': int(synced), 'skipped': int(skipped), 'errors': int(errors)}
    return summary, (str(error_list[0]) if errors and not synced and error_list else '')


def recorded(kind, func, summarize, trigger=MANUAL, user=None):
    """func()을 실행하고 실행 기록을 남긴다. 결과는 그대로 돌려준다."""
    run = MasterSyncRun.objects.create(
        kind=kind, trigger=trigger, user=user if getattr(user, 'is_authenticated', False) else None)
    try:
        result = func()
    except Exception as exc:
        _finish(run, MasterSyncRun.FAILED, {}, str(exc))
        raise
    summary, error = summarize(result)
    _finish(run, MasterSyncRun.FAILED if error else MasterSyncRun.DONE, summary, error)
    return result


def _finish(run, status, summary, error):
    run.status, run.summary, run.error = status, summary, (error or '')[:300]
    run.finished_at = timezone.now()
    run.save(update_fields=['status', 'summary', 'error', 'finished_at'])


def _name(user):
    """사용자 관리의 '표시 이름' → 이름 → 아이디 순."""
    profile = getattr(user, 'profile', None)
    return (getattr(profile, 'display_name', '') or user.get_full_name() or user.username)


def describe(run):
    """화면 한 줄: '2026-12-03 03:20 · 자동 · 신규 3 · 갱신 120'"""
    if run is None:
        return {'text': '최근 동기화 기록 없음', 'failed': False, 'empty': True}
    who = '자동' if run.trigger == AUTO else (_name(run.user) if run.user else '수동')
    at = timezone.localtime(run.finished_at or run.started_at).strftime('%Y-%m-%d %H:%M')
    if run.status == MasterSyncRun.RUNNING:
        detail = '실행 중'
    elif run.status == MasterSyncRun.FAILED:
        detail = '실패' + (f' ({run.error[:60]})' if run.error else '')
    else:
        detail = ' · '.join(f'{label} {run.summary.get(key, 0):,}' for key, label in LABELS[run.kind]
                            if key != 'errors' or run.summary.get(key))
    return {'text': f'최근 동기화 {at} · {who} · {detail}', 'failed': run.status == MasterSyncRun.FAILED, 'empty': False}


def last_runs():
    """종류별 가장 최근 실행의 화면 문구. {'vendors': {...}, 'items': {...}, ...}"""
    return {kind: describe(MasterSyncRun.objects.filter(kind=kind).select_related('user').first())
            for kind in (VENDORS, ITEMS, LINK_VENDORS, BOM)}


def last_bom_sync_text():
    """BOM 화면의 '마지막 동기화' 시각 (한국 시각). 기록이 없으면 빈 문자열."""
    run = MasterSyncRun.objects.filter(kind=BOM, status=MasterSyncRun.DONE).first()
    if not run:
        return ''
    return timezone.localtime(run.finished_at).strftime('%Y-%m-%d %H:%M') + (' (자동)' if run.trigger == AUTO else '')


def refresh_all_bom():
    """등록된 모품의 BOM을 지우지 않고 하나씩 ERP 값으로 바꾼다. (성공, ERP에 BOM 없음, 오류 수, 오류 목록)

    모품 하나의 BOM은 ERP 조회가 성공해 자품이 하나라도 왔을 때만 바뀐다 (erp_api.sync_single_bom).
    조회 실패·ERP에 BOM 없음이면 있던 BOM을 그대로 둔다.
    """
    from . import erp_api
    from .models import Product

    synced = skipped = errors = streak = 0
    error_list = []
    for part_no in list(Product.objects.order_by('part_no').values_list('part_no', flat=True)):
        try:
            ok, _count, err = erp_api.sync_single_bom(part_no)
        except Exception as exc:
            ok, err = False, str(exc)
        if ok:
            synced, streak = synced + 1, 0
        elif err == NO_BOM:
            skipped, streak = skipped + 1, 0
        else:
            errors, streak = errors + 1, streak + 1
            error_list.append(f'{part_no}: {err}')
            if streak >= STOP_AFTER_FAILURES:
                error_list.append(f'ERP 조회가 {streak}번 연달아 실패해 중단했습니다. 남은 모품의 BOM은 그대로 둡니다.')
                break
    return synced, skipped, errors, error_list
