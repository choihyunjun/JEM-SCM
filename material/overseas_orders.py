"""고객 출하 관리의 해외출하 현황: 고객(경신) 포털의 해외 수주 내역을 올려 두고, 수주마다 얼마나 출하했는지 보여 준다.

엑셀 'MASTER 파일'의 해외출하(포털 수주 내역을 붙여 두는 시트)·해외출하현황(계산 시트)을 대신한다.
계산은 엑셀과 같다 (2026-12-07 사용자 파일의 수식 확인):
  - 출하(납품)수량 = 납품 내역에서 수주번호·수주항번·품번이 모두 같은 줄의 납품수량 합계
  - 잔량 = 수주량 - 출하수량, 진행률 = 출하수량 ÷ 수주량
  - 출하상태: 출하수량 0이면 미출하, 수주량 이상이면 출하완료, 그 사이는 부분출하
  - 송장번호·입하일자 = 짝지어진 납품 줄의 값을 겹치지 않게 모은 것
조회·계산 전용이라 재고는 바꾸지 않는다. 포털 파일의 단가는 읽지 않는다.
"""
from collections import defaultdict

import openpyxl
from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from .customer_shipping import (CUSTOMER, EDIT, MAX_PASTE_CHARS, MAX_UPLOAD_BYTES, PASTE_NAME, _back, _day, _int,
                                _norm, _padded, _text, read_pasted_table)
from .models import CustomerOverseasOrder, CustomerShipRecord

SOURCE_SHEET = '해외출하'          # MASTER 파일을 올리면 이 시트를 먼저 본다
STATES = (('open', '미출하'), ('partial', '부분출하'), ('done', '출하완료'))
STATE_NAMES = dict(STATES)

# 포털 파일 머리글(공백 제거·소문자) → 저장 칸
HEADER_FIELDS = {
    '수주번호': 'order_no', '수주항번': 'order_line', '품번': 'customer_part_no', '품명': 'part_name',
    '업체품번': 'part_no', '수주량': 'order_qty', '입고요청일': 'due_date', '전체비고': 'order_remark',
    '품목비고': 'item_remark', 'box수량': 'box_qty', '봉지수량': 'pack_qty', '공급업체': 'supplier',
}
REQUIRED_FIELDS = ('order_no', 'order_line', 'customer_part_no', 'order_qty', 'due_date')
SAVED_FIELDS = ('part_no', 'part_name', 'order_qty', 'due_date', 'order_remark', 'item_remark', 'box_qty',
                'pack_qty', 'supplier')


# ---------------------------------------------------------------------------
# 파일 읽기
# ---------------------------------------------------------------------------
def _find_table(workbook):
    """해외 수주 표가 있는 시트, 머리글 줄 번호, 열 위치를 찾는다."""
    names = workbook.sheetnames
    for name in [n for n in names if n == SOURCE_SHEET] + [n for n in names if n != SOURCE_SHEET]:
        sheet = workbook[name]
        for row_no, row in enumerate(sheet.iter_rows(min_row=1, max_row=15, values_only=True), 1):
            columns = {}
            for index, cell in enumerate(row):
                field = HEADER_FIELDS.get(_norm(cell))
                if field and field not in columns:
                    columns[field] = index
            if all(field in columns for field in REQUIRED_FIELDS):
                return sheet, row_no, columns
    return None, None, None


def read_order_rows(workbook):
    """해외 수주 줄을 읽는다. (시트 이름, 줄 목록, 읽지 못한 줄 번호 목록)

    같은 수주번호·항번·품번이 파일에 두 번 있으면 아래 줄을 쓴다.
    """
    sheet, header_row, columns = _find_table(workbook)
    if sheet is None:
        raise ValueError('해외 수주 표를 찾지 못했습니다. 수주번호·수주항번·품번·수주량·입고요청일 머리글이 있는 '
                         '파일인지 확인해 주세요.')
    found, problems = {}, []
    for row_no, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), header_row + 1):
        def cell(field):
            index = columns.get(field)
            return row[index] if index is not None and index < len(row) else None

        order_no, part = _text(cell('order_no'), 30), _text(cell('customer_part_no'), 50)
        if not order_no and not part:
            continue                                    # 빈 줄 (수식만 걸린 줄 포함)
        quantity, due_date = _int(cell('order_qty')), _day(cell('due_date'))
        order_line = _padded(cell('order_line'), 5)
        if not order_no or not order_line or not part or quantity is None or quantity < 0 or due_date is None:
            problems.append(row_no)
            continue
        found[(order_no, order_line, part)] = {
            'order_no': order_no, 'order_line': order_line, 'customer_part_no': part,
            'part_no': _text(cell('part_no'), 50) or part,
            'part_name': _text(cell('part_name'), 200),
            'order_qty': quantity, 'due_date': due_date,
            'order_remark': _text(cell('order_remark'), 200),
            'item_remark': _text(cell('item_remark'), 200),
            'box_qty': _int(cell('box_qty')), 'pack_qty': _int(cell('pack_qty')),
            'supplier': _text(cell('supplier'), 100),
        }
    return sheet.title, list(found.values()), problems


# ---------------------------------------------------------------------------
# 저장
# ---------------------------------------------------------------------------
@transaction.atomic
def save_order_rows(rows, user):
    """수주 줄을 넣는다. 이미 있는 수주(번호·항번·품번이 같은 것)는 내용이 달라졌을 때만 고친다.

    파일에 없는 수주는 지우지 않는다 (포털에서 기간을 좁혀 받은 파일을 올려도 앞선 수주가 남도록).
    돌려주는 값: (새로 넣은 수, 고친 수, 그대로인 수)
    """
    have = {(order.order_no, order.order_line, order.customer_part_no): order
            for order in CustomerOverseasOrder.objects.filter(customer=CUSTOMER,
                                                              order_no__in={row['order_no'] for row in rows})}
    made = changed = same = 0
    for row in rows:
        order = have.get((row['order_no'], row['order_line'], row['customer_part_no']))
        if order is None:
            CustomerOverseasOrder.objects.create(customer=CUSTOMER, updated_by=user, **row)
            made += 1
        elif any(getattr(order, field) != row[field] for field in SAVED_FIELDS):
            for field in SAVED_FIELDS:
                setattr(order, field, row[field])
            order.updated_by = user
            order.save()
            changed += 1
        else:
            same += 1
    return made, changed, same


# ---------------------------------------------------------------------------
# 계산
# ---------------------------------------------------------------------------
def _has_word(order, word):
    """찾는 글자가 수주번호·진영 품번·고객 품번·품명 어디에든 들어 있는지 (대소문자 구분 없음)."""
    return any(word in (value or '').upper()
               for value in (order.order_no, order.part_no, order.customer_part_no, order.part_name))


def overseas_status(state='', word=''):
    """수주마다 출하수량·잔량·진행률·출하상태·송장번호·입하일자를 붙인 표.

    word를 주면 수주번호·품번·품명에 그 글자가 든 수주만 세고, state를 주면 그중 그 상태만 남긴다.
    돌려주는 값: {'lines': [...], 'counts': {상태: 건수}, 'total': (찾은) 전체 건수, 'registered': 등록된 전체 건수,
                 'order_qty'·'shipped'·'remaining': 합계, 'latest': 마지막으로 등록(수정)한 수주,
                 'parts': 검색 칸 목록에 쓸 품번들 [{'code', 'also', 'name'}]}
    """
    orders = list(CustomerOverseasOrder.objects.filter(customer=CUSTOMER).select_related('updated_by'))
    shipped = defaultdict(lambda: {'quantity': 0, 'invoices': {}, 'arrivals': set()})
    if orders:
        records = (CustomerShipRecord.objects
                   .filter(customer=CUSTOMER, order_no__in={order.order_no for order in orders})
                   .values_list('order_no', 'order_line', 'customer_part_no', 'quantity', 'invoice_no',
                                'invoice_date', 'arrival_date'))
        for order_no, order_line, part, quantity, invoice_no, invoice_date, arrival_date in records:
            entry = shipped[(order_no, order_line, part)]
            entry['quantity'] += quantity or 0
            entry['invoices'].setdefault(invoice_no, invoice_date)
            if arrival_date:
                entry['arrivals'].add(arrival_date)
    lines, counts = [], {key: 0 for key, _ in STATES}
    parts = {}
    for order in orders:
        code = order.part_no or order.customer_part_no
        parts.setdefault(code, {'code': code, 'also': order.customer_part_no if order.customer_part_no != code else '',
                                'name': order.part_name})
    word = (word or '').strip().upper()
    registered = len(orders)
    latest = max(orders, key=lambda order: order.updated_at, default=None)
    if word:
        orders = [order for order in orders if _has_word(order, word)]
    for order in orders:
        entry = shipped.get((order.order_no, order.order_line, order.customer_part_no))
        done = entry['quantity'] if entry else 0
        key = 'open' if done == 0 else 'done' if done >= order.order_qty else 'partial'
        counts[key] += 1
        lines.append({
            'order': order, 'shipped': done, 'remaining': order.order_qty - done,
            'percent': min(100, round(done * 100 / order.order_qty)) if order.order_qty else None,
            'state': key, 'state_name': STATE_NAMES[key],
            'invoices': sorted(entry['invoices'].items(), key=lambda pair: (pair[1], pair[0])) if entry else [],
            'arrivals': sorted(entry['arrivals']) if entry else [],
        })
    shown = [line for line in lines if not state or line['state'] == state]
    return {
        'lines': shown, 'counts': counts, 'total': len(lines), 'latest': latest, 'registered': registered,
        'parts': sorted(parts.values(), key=lambda part: part['code']),
        'order_qty': sum(line['order'].order_qty for line in shown),
        'shipped': sum(line['shipped'] for line in shown),
        'remaining': sum(line['remaining'] for line in shown),
    }


# ---------------------------------------------------------------------------
# 화면 (탭 자체는 customer_shipping 화면이 그린다)
# ---------------------------------------------------------------------------
@require_POST
@wms_permission_required(EDIT)
def customer_overseas_upload(request):
    """해외출하 등록: 포털의 해외 수주 내역을 파일이나 붙여넣기로 올린다."""
    def back():
        return _back('overseas')

    upload_file = request.FILES.get('file')
    pasted = request.POST.get('pasted') or ''
    by_paste = not upload_file and bool(pasted.strip())
    if upload_file and pasted.strip():
        messages.error(request, '파일과 붙여넣기 중 하나만 써 주세요. 둘 다 들어 있어서 등록하지 않았습니다.')
        return back()
    if not upload_file and not by_paste:
        messages.error(request, '등록할 파일을 고르거나, 엑셀에서 복사한 내용을 붙여넣어 주세요.')
        return back()
    if by_paste:
        if len(pasted) > MAX_PASTE_CHARS:
            messages.error(request, '붙여넣은 내용이 너무 많습니다. 이만큼 많은 자료는 엑셀 파일로 올려 주세요.')
            return back()
        try:
            workbook = read_pasted_table(pasted)
        except ValueError as error:
            messages.error(request, str(error))
            return back()
    else:
        name = upload_file.name or ''
        if not name.lower().endswith(('.xlsx', '.xlsm')):
            messages.error(request, '엑셀 파일(.xlsx, .xlsm)만 올릴 수 있습니다. 옛 형식(.xls)이나 CSV는 엑셀에서 '
                                    '"다른 이름으로 저장 → Excel 통합 문서(.xlsx)"로 바꿔서 올려 주세요.')
            return back()
        if upload_file.size > MAX_UPLOAD_BYTES:
            messages.error(request, '파일이 너무 큽니다 (30MB 초과).')
            return back()
        try:
            workbook = openpyxl.load_workbook(upload_file, read_only=True, data_only=True, keep_links=False)
        except Exception:
            messages.error(request, '엑셀 파일을 열지 못했습니다. 파일이 손상됐거나 암호가 걸려 있는지 확인해 주세요.')
            return back()
    try:
        sheet_name, rows, problems = read_order_rows(workbook)
    except ValueError as error:
        messages.error(request, '붙여넣은 내용에서 해외 수주 표를 찾지 못했습니다. 머리글 줄(수주번호·수주항번·품번·수주량·'
                                '입고요청일이 있는 줄)까지 함께 복사했는지 확인해 주세요.' if by_paste else str(error))
        return back()
    finally:
        workbook.close()
    if not rows:
        messages.error(request, '붙여넣은 내용에서 읽을 수 있는 해외 수주가 없습니다. 머리글 아래의 자료 줄도 함께 '
                                '복사했는지 확인해 주세요.' if by_paste
                       else f"'{sheet_name}' 시트에서 읽을 수 있는 해외 수주가 없습니다.")
        return back()
    made, changed, same = save_order_rows(rows, request.user)
    source = f'붙여넣은 {len(rows):,}건' if by_paste else f"'{sheet_name}' 시트 {len(rows):,}건"
    messages.success(request, f'{source} 중 새로 등록 {made:,}건, 내용이 달라져 고친 것 {changed:,}건, '
                              f'그대로인 것 {same:,}건.')
    if problems:
        shown = ', '.join(map(str, problems[:10])) + (' …' if len(problems) > 10 else '')
        where = '붙여넣은 내용의 줄 번호' if by_paste else '엑셀 줄 번호'
        messages.warning(request, f'읽지 못해 건너뛴 줄 {len(problems)}건 ({where}: {shown}). '
                                  '수주번호·수주항번·품번·수주량·입고요청일 중 빈 칸이 있는 줄입니다.')
    return back()


@require_POST
@wms_permission_required(EDIT)
def customer_overseas_delete(request, order_id):
    """잘못 올린 수주 한 줄을 뺀다. 납품 내역은 건드리지 않는다."""
    order = get_object_or_404(CustomerOverseasOrder, pk=order_id, customer=CUSTOMER)
    label = f'{order.order_no}-{order.order_line} {order.customer_part_no}'
    order.delete()
    messages.success(request, f'수주 {label}을(를) 해외출하 현황에서 뺐습니다. 납품 내역은 그대로입니다.')
    return _back('overseas')
