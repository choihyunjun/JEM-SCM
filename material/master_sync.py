"""ERP 마스터 동기화(거래처·품목·업체 연결·BOM)의 실행 기록과 자동 실행.

- 실행 기록: 언제, 누가(자동/사람), 몇 건을 처리했는지 MasterSyncRun에 남긴다.
  예전에는 결과 안내 문구만 한 번 뜨고 사라져 마지막 동기화 시점을 알 수 없었다.
- 자동 실행: 거래처·품목·BOM은 화면 단추로만 돌았다(2026-12-03 확인). 매일 새벽 cron이
  `manage.py sync_erp_master`로 돌린다.
- BOM 자동 갱신은 화면의 [전체 동기화]와 방식이 다르다. 화면의 것(erp_api.sync_all_bom)은 BOM을 전부 지운 뒤
  다시 받기 때문에, 도중에 ERP가 끊기면 받지 못한 BOM이 사라진다. 자동 실행은 지우지 않고 모품마다 ERP 조회가
  성공했을 때만 그 모품의 BOM을 바꾼다. ERP가 응답하지 않으면 있던 BOM을 그대로 둔다.
- 새 BOM 찾기: ERP는 모품을 지정해야만 BOM을 준다(전체 목록 조회가 없다). 그래서 등록된 모품만 갱신하면
  새 제품의 BOM은 영영 들어오지 않는다. 품목 마스터에서 계정구분이 제품인데 SCM에 BOM이 없는 품목을
  ERP에 하나씩 물어 있으면 등록한다. 단, 최근 1년 입출고가 있었거나 지금 재고가 있는 제품만 묻는다.
  (2026-12-03 운영: BOM 없는 제품 4,320개 중 약 65%가 ERP에 BOM이 있는데, 그 3분의 2는 올해 움직임이 없는
  단종·휴면 품번이었다. 다시 쓰기 시작하면 움직임이 생긴 날 대상에 들어온다)
- 변경분만 받기: ERP 조회에는 "확인일시(confirmDt) 이후 추가·변경된 것만" 조건이 있다 (2026-12-03 운영 확인:
  품목 전체 29,890건 5.7초 ↔ 최근 7일 변경 41건 0.1초, 입력·수정일 기준과 정확히 일치).
  · 거래처·품목: 낮에 1시간마다 변경분만 받는다(`sync_erp_master --changes`). 새벽 전체 동기화는 그대로 둔다.
  · BOM: ERP가 모품을 지정해야만 답하므로 모품마다 "바뀐 게 있나"만 먼저 묻고, 있을 때만 다시 받는다.
    자품 삭제가 변경분에 잡히는지는 확인하지 못했다. 그래서 일요일에는 전체를 다시 받는다.
"""
from datetime import timedelta

from django.utils import timezone

from .models import MasterSyncRun

VENDORS, ITEMS, LINK_VENDORS, BOM = 'vendors', 'items', 'link_vendors', 'bom'
MANUAL, AUTO = 'manual', 'auto'
NO_BOM = 'ERP에 BOM 데이터 없음'       # erp_api.sync_single_bom이 돌려주는 문구
ACTIVE_DAYS = 365                      # 새 BOM 찾기 대상: 이 기간에 입출고가 있었거나 지금 재고가 있는 제품
STOP_AFTER_FAILURES = 20               # ERP 조회가 연달아 이만큼 실패하면 ERP 장애로 보고 멈춘다
AUTO_LINK_MONTHS = 1                   # 새벽 자동 실행에서 입고 이력을 훑는 기간. 매일 돌므로 한 달이면 넉넉하다
SINCE_MARGIN = timedelta(minutes=30)   # 변경분 기준 시각을 지난 실행 시작보다 이만큼 앞당긴다 (ERP와 시계 차이·실행 중 변경 대비)
FULL_BOM_WEEKDAY = 6                   # 일요일(월=0)에는 BOM 전체를 다시 받는다
KEEP_ERRORS = 100                      # 실행 기록에 남기는 오류 품번·사유의 최대 개수

# 화면에 보여 줄 (요약 키, 이름)
LABELS = {
    VENDORS: (('created', '신규'), ('updated', '갱신')),
    ITEMS: (('created', '신규'), ('updated', '갱신')),
    LINK_VENDORS: (('updated', '연결'),),
    BOM: (('synced', '갱신'), ('new', '신규 BOM'), ('errors', '오류')),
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
    _keep_errors(summary, error_list)
    return summary, (str(error_list[0]) if errors and not synced and error_list else '')


def auto_bom_summary(result):
    """auto_bom 결과. 새로 찾은 BOM 수(new)가 더 있다."""
    summary = {key: int(result[key]) for key in ('synced', 'new', 'skipped', 'errors')}
    _keep_errors(summary, result['error_list'])
    failed = result['errors'] and not result['synced'] and not result['new'] and result['error_list']
    return summary, (str(result['error_list'][0]) if failed else '')


def _keep_errors(summary, error_list):
    """오류가 난 품번과 사유를 실행 기록에 남긴다. 2026-12-03 첫 실행에서 43건이 실패했는데 건수만 남아 원인을 볼 수 없었다."""
    if error_list:
        summary['error_list'] = [str(line)[:200] for line in error_list[:KEEP_ERRORS]]


def changed_since(kind):
    """변경분 조회 기준 시각(ERP 형식 yyyyMMddHHmmss). 성공한 실행 기록이 없으면 None → 전체를 받는다."""
    run = MasterSyncRun.objects.filter(kind=kind, status=MasterSyncRun.DONE).first()
    if run is None:
        return None
    return timezone.localtime(run.started_at - SINCE_MARGIN).strftime('%Y%m%d%H%M%S')


def last_failed_bom_parts():
    """지난 BOM 실행에서 오류가 난 모품. 변경분만 받는 날에도 이것들은 다시 받는다."""
    run = MasterSyncRun.objects.filter(kind=BOM).exclude(status=MasterSyncRun.RUNNING).first()
    lines = (run.summary or {}).get('error_list', []) if run else []
    return [line.split(': ', 1)[0] for line in lines if ': ' in line]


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
                            if ((key in run.summary) if key == 'new' else (key != 'errors' or run.summary.get(key))))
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


def refresh_all_bom(confirm_dt=None, always=()):
    """등록된 모품의 BOM을 지우지 않고 하나씩 ERP 값으로 바꾼다. (성공, 건너뜀, 오류 수, 오류 목록)

    모품 하나의 BOM은 ERP 조회가 성공해 자품이 하나라도 왔을 때만 바뀐다 (erp_api.sync_single_bom).
    조회 실패·ERP에 BOM 없음이면 있던 BOM을 그대로 둔다.
    confirm_dt를 주면 그 시각 이후 ERP에서 바뀐 모품만 다시 받고 나머지는 건너뛴다. always의 모품은 바뀌지 않았어도 받는다.
    """
    from .models import Product

    part_nos = list(Product.objects.order_by('part_no').values_list('part_no', flat=True))
    return _sync_each(part_nos, '중단했습니다. 남은 모품의 BOM은 그대로 둡니다.', confirm_dt=confirm_dt, always=set(always))


def _sync_one(part_no, confirm_dt=None):
    """(성공 여부, 실패 사유). 예외는 종류까지 사유에 적는다."""
    from . import erp_api
    try:
        if confirm_dt:                          # 바뀐 게 있나만 먼저 묻는다. 없으면 건너뜀으로 센다
            ok, items, err = erp_api.fetch_erp_bom(part_no, confirm_dt=confirm_dt)
            if not ok:
                return False, err or 'ERP 조회 실패'
            if not items:
                return False, NO_BOM
        ok, _count, err = erp_api.sync_single_bom(part_no)
    except Exception as exc:
        return False, f'{type(exc).__name__}: {exc}'
    return ok, err


def _sync_each(part_nos, stop_message, skip_registered=False, confirm_dt=None, always=()):
    """품번마다 ERP BOM을 받는다. (성공, ERP에 BOM 없음, 오류 수, 오류 목록)

    실패한 품번은 모두 돈 뒤에 한 번 더 시도한다. 10분마다 도는 재고 동기화와 겹쳐 DB 쓰기가 잠깐 막히거나
    ERP가 순간 응답하지 않은 경우를 되살리기 위해서다. 연달아 실패해 중단한 경우(ERP 장애)는 다시 시도하지 않는다.
    """
    from .models import Product

    synced = skipped = streak = 0
    failed, stopped = [], ''
    for part_no in part_nos:
        if skip_registered and Product.objects.filter(part_no=part_no).exists():
            continue                                   # 이번 실행에서 다른 제품의 반제품으로 이미 들어왔다
        ok, err = _sync_one(part_no, None if part_no in always else confirm_dt)
        if ok:
            synced, streak = synced + 1, 0
        elif err == NO_BOM:
            skipped, streak = skipped + 1, 0
        else:
            streak += 1
            failed.append((part_no, err))
            if streak >= STOP_AFTER_FAILURES:
                stopped = f'ERP 조회가 {streak}번 연달아 실패해 {stop_message}'
                break
    if not stopped:
        still = []
        for part_no, _first_error in failed:
            ok, err = _sync_one(part_no, None if part_no in always else confirm_dt)
            if ok:
                synced += 1
            elif err == NO_BOM:
                skipped += 1
            else:
                still.append((part_no, err))
        failed = still
    error_list = [f'{part_no}: {err}' for part_no, err in failed] + ([stopped] if stopped else [])
    return synced, skipped, len(failed), error_list


def discover_new_bom():
    """품목 마스터의 제품 중 SCM에 BOM이 없고 요즘 쓰는 것을 ERP에 물어, 있으면 등록한다. (새로 등록, ERP에도 없음, 오류 수, 오류 목록)

    '요즘 쓰는 것' = 최근 ACTIVE_DAYS일 안에 수불 기록이 있거나 지금 재고가 0이 아닌 제품.

    반제품은 등록되는 제품의 자품으로 함께 들어온다 (erp_api.sync_single_bom → sync_sub_boms).
    """
    from orders.models import Part

    from datetime import timedelta

    from .models import MaterialStock, MaterialTransaction, Product

    have = set(Product.objects.values_list('part_no', flat=True))
    since = timezone.now() - timedelta(days=ACTIVE_DAYS)
    in_use = set(MaterialTransaction.objects.filter(part__account_type='FINISHED', date__gte=since)
                 .values_list('part__part_no', flat=True).distinct())
    in_use |= set(MaterialStock.objects.filter(part__account_type='FINISHED').exclude(quantity=0)
                  .values_list('part__part_no', flat=True).distinct())
    candidates = sorted(no for no in Part.objects.filter(account_type='FINISHED').values_list('part_no', flat=True)
                        if no and no not in have and no in in_use)
    return _sync_each(candidates, '새 BOM 찾기를 중단했습니다.', skip_registered=True)


def auto_bom(full=False):
    """새벽 자동 실행: 등록된 BOM 갱신 → 새 BOM 찾기.

    평소에는 지난 성공 실행 이후 ERP에서 바뀐 모품(과 지난번에 오류 난 모품)만 다시 받는다.
    일요일, full=True, 성공 기록이 없을 때는 전체를 다시 받는다.
    """
    confirm_dt = None if full or timezone.localtime().weekday() == FULL_BOM_WEEKDAY else changed_since(BOM)
    if confirm_dt:
        synced, skipped, errors, error_list = refresh_all_bom(confirm_dt=confirm_dt, always=last_failed_bom_parts())
    else:
        synced, skipped, errors, error_list = refresh_all_bom()
    result = {'synced': synced, 'skipped': skipped, 'errors': errors, 'error_list': list(error_list), 'new': 0}
    if errors and not synced:          # ERP가 아예 답하지 않는다. 새 BOM 찾기는 다음 날로 미룬다
        return result
    found, _none, new_errors, new_error_list = discover_new_bom()
    result['new'] = found
    result['errors'] += new_errors
    result['error_list'] += new_error_list
    return result
