"""성형 가동률 조회의 「품번별 생산」 탭과 차트 탭의 품목별 점유율: 어떤 품번을 어느 호기에서 몇 개 만들었는지.

- 자료: ERP에서 받아 온 성형 실적(MoldingProductDetail: 날짜·호기·주야간·품번·양품·불량).
  품번별 실적이 없는 옛 기록은 가동률 기록의 '생산품번' 글("품번: 수량, …")에서 수량만 읽는다(불량은 알 수 없어 0).
- 기간: 날짜 범위로 자른다(최대 366일). 가동률 화면의 연·월과 따로 움직인다.
- 기준 외 호기: 성형 마스터에 그 품번의 생산호기가 등록돼 있는데 다른 호기에서 만든 경우 표시한다.
- 가동 시간은 품번별로 나눌 수 없어(한 근무조에 여러 품번) 넣지 않는다.
- 기존 가동률 집계(views._molding_analytics_context)와 엑셀 종합보고서는 건드리지 않는다.
"""
import calendar
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse

from orders.decorators import staff_only
from orders.models import Part
from .models import MoldingDailyRecord, MoldingMaster, MoldingProductDetail

MAX_DAYS = 366
SHARE_TOP = 9                       # 점유율 그래프: 큰 것 9개 + 기타
OTHERS, NO_GROUP = '기타', '미분류'
_TEXT_ITEM = re.compile(r'([\w\-]+)\s*:\s*([\d,]+)')


def production_rows(start, end):
    """기간 안의 생산 기록을 한 줄씩. [{date, shift, code, ton, part, name, good, bad}]"""
    records = {r.pk: r for r in MoldingDailyRecord.objects.filter(date__gte=start, date__lte=end).select_related('machine')}
    rows, covered = [], set()
    for detail in MoldingProductDetail.objects.filter(record_id__in=list(records)).order_by('record__date', 'id'):
        record = records[detail.record_id]
        covered.add(record.pk)
        if detail.good_qty or detail.bad_qty:
            rows.append(_row(record, detail.item_cd.strip(), detail.item_nm.strip(), detail.good_qty, detail.bad_qty))
    for record in records.values():          # 품번별 실적이 없는 옛 기록
        if record.pk in covered or not record.product_part_no:
            continue
        for found in _TEXT_ITEM.finditer(record.product_part_no):
            quantity = int(found.group(2).replace(',', '') or 0)
            if quantity:
                rows.append(_row(record, found.group(1).strip(), '', quantity, 0))
    rows.sort(key=lambda row: (row['date'], row['code'], row['shift'], row['part']))
    return rows


def _row(record, part, name, good, bad):
    return {'date': record.date, 'shift': record.shift, 'code': record.machine.code, 'ton': record.machine.tonnage,
            'part': part, 'name': name, 'good': good, 'bad': bad}


def _rate(bad, total):
    return round(bad * 100 / total, 2) if total else 0.0


def _numbers(rows):
    good, bad = sum(row['good'] for row in rows), sum(row['bad'] for row in rows)
    return {'good': good, 'bad': bad, 'total': good + bad, 'rate': _rate(bad, good + bad),
            'days': len({row['date'] for row in rows})}


def _master_machines(parts):
    """성형 마스터에 등록된 품번별 생산호기. {품번: {호기, …}}"""
    known = defaultdict(set)
    for part_no, code in (MoldingMaster.objects.filter(part_no__in=parts, machine__isnull=False)
                          .values_list('part_no', 'machine__code')):
        known[part_no].add(code)
    return known


def build_part_production(start, end):
    """품번 기준·호기 기준 두 가지 묶음과 합계."""
    rows = production_rows(start, end)
    names = {}
    by_part, by_machine = defaultdict(list), defaultdict(list)
    for row in rows:
        by_part[row['part']].append(row)
        by_machine[row['code']].append(row)
        if row['name'] and row['part'] not in names:
            names[row['part']] = row['name']
    missing = [part for part in by_part if part not in names]
    if missing:
        names.update({no: name for no, name in Part.objects.filter(part_no__in=missing).values_list('part_no', 'part_name') if name})
    master = _master_machines(list(by_part))

    parts = []
    for part, items in by_part.items():
        machines = defaultdict(list)
        for row in items:
            machines[row['code']].append(row)
        known = master.get(part, set())
        parts.append({
            'part': part, 'name': names.get(part, ''), **_numbers(items),
            'machines': sorted(({'code': code, 'ton': group[0]['ton'], **_numbers(group), 'off_master': bool(known) and code not in known}
                                for code, group in machines.items()), key=lambda m: -m['total']),
            'master': sorted(known),
            'daily': [{'date': row['date'].isoformat(), 'shift': row['shift'], 'code': row['code'], 'ton': row['ton'],
                       'good': row['good'], 'bad': row['bad']} for row in items],
        })
    parts.sort(key=lambda p: (-p['total'], p['part']))

    machines = []
    for code, items in by_machine.items():
        made = defaultdict(list)
        for row in items:
            made[row['part']].append(row)
        machines.append({
            'code': code, 'ton': items[0]['ton'], **_numbers(items),
            'parts': sorted(({'part': part, 'name': names.get(part, ''), **_numbers(group),
                              'off_master': bool(master.get(part)) and code not in master[part]}
                             for part, group in made.items()), key=lambda p: -p['total']),
        })
    machines.sort(key=lambda m: (m['ton'], m['code']))
    return {'from': start.isoformat(), 'to': end.isoformat(), 'total': _numbers(rows),
            'parts': parts, 'machines': machines}


def _top(amounts):
    """큰 것부터 SHARE_TOP개, 나머지는 '기타'로 묶는다. [{label, qty}]"""
    ranked = sorted(((label, qty) for label, qty in amounts.items() if qty > 0), key=lambda item: (-item[1], item[0]))
    top = [{'label': label, 'qty': qty} for label, qty in ranked[:SHARE_TOP]]
    rest = sum(qty for _, qty in ranked[SHARE_TOP:])
    if rest:
        top.append({'label': f'{OTHERS} ({len(ranked) - SHARE_TOP}종)', 'qty': rest})
    return top


def build_share(start, end):
    """생산수량 점유율(양품+불량). 품목군별과 품번별."""
    by_part, names = defaultdict(int), {}
    for row in production_rows(start, end):
        by_part[row['part']] += row['good'] + row['bad']
        if row['name']:
            names.setdefault(row['part'], row['name'])
    groups = {no: group for no, group in Part.objects.filter(part_no__in=list(by_part)).values_list('part_no', 'part_group')}
    by_group = defaultdict(int)
    for part, qty in by_part.items():
        by_group[groups.get(part) or NO_GROUP] += qty
    return {'group': _top(by_group), 'part': _top(by_part), 'names': {part: names.get(part, '') for part in by_part}}


def month_range(year, month):
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def month_context(year, month):
    """가동률 조회 화면에 얹는 값: 차트 탭의 점유율 그래프와 품번별 생산 탭의 기본 기간."""
    start, end = month_range(year, month)
    return {'part_share_data': json.dumps(build_share(start, end), ensure_ascii=False),
            'parts_from': start.isoformat(), 'parts_to': end.isoformat()}


def _day(text):
    try:
        return datetime.strptime(text or '', '%Y-%m-%d').date()
    except ValueError:
        return None


@login_required
@staff_only(as_json=True, perm='can_portal_molding')
def molding_part_production(request):
    """품번별 생산 탭이 부르는 자료(JSON). from/to는 YYYY-MM-DD."""
    start, end = _day(request.GET.get('from')), _day(request.GET.get('to'))
    if not start or not end:
        return JsonResponse({'error': '기간을 날짜로 넣어 주세요.'}, status=400)
    if end < start:
        return JsonResponse({'error': '끝나는 날이 시작하는 날보다 빠릅니다.'}, status=400)
    if end - start > timedelta(days=MAX_DAYS - 1):
        return JsonResponse({'error': f'기간은 {MAX_DAYS}일까지 볼 수 있습니다.'}, status=400)
    return JsonResponse(build_part_production(start, end))
