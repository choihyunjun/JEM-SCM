"""경신출하관리의 박스 라벨 인쇄: 출하리스트의 줄을 박스마다 한 장씩 라벨로 찍는다 (엑셀 「경신 라벨 프로그램」).

엑셀에서는 출하리스트를 보고 품번·LOT·시작/종료 시리얼을 입력폼에 다시 옮겨 적었다. 여기서는 출하리스트가
이미 계산해 둔 값(박스 수, 박스별 시리얼)을 그대로 쓴다.

인쇄는 [발행하고 인쇄]로만 한다. 누르면 그 라벨들이 발행내역(shipping_label_log)에 쌓이고, 그 뒤로 같은
품번·LOT·시리얼은 새 라벨로 다시 나오지 않는다. 이미 발행한 라벨을 다시 찍는 것은 재발행이고, 확인을 거친다.
아직 발행하지 않은 라벨은 화면에만 보이고 인쇄되지 않는다 (기록 없이 찍혀 나가는 것을 막는다).

바코드는 Code 128(B 세트)이고 내용은 엑셀과 같다: P품번 + Q수량 + S LOT(yyyymmdd) + B시리얼(4자리).
글꼴을 쓰지 않고 막대를 직접 그리므로 PC에 바코드 글꼴이 없어도 된다.
"""
from datetime import timedelta
from pathlib import Path

import openpyxl
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from orders.access import has_permission
from orders.decorators import wms_permission_required
from .customer_shipping import CUSTOMER, EDIT, VIEW, _day, _items, shipping_list
from .models import CustomerShipLabel
from .shipping_label_log import history_counts, read_label_history, save_label_history, void_serials

PER_SHEET = 4                   # A4 가로 한 장에 4개 (좌상 → 좌하 → 우상 → 우하, 엑셀 양식과 같은 순서)
MAX_LABELS = 2000               # 한 번에 만들 라벨 수의 한도 (수량을 잘못 넣은 줄 때문에 화면이 멈추지 않게)
START_B, STOP = 104, 106

# Code 128 기호값(0~106)별 막대·공백 너비. 막대부터 번갈아 가며, 종료(106)만 7칸이고 나머지는 6칸(합 11).
PATTERNS = (
    '212222', '222122', '222221', '121223', '121322', '131222', '122213', '122312', '132212', '221213',
    '221312', '231212', '112232', '122132', '122231', '113222', '123122', '123221', '223211', '221132',
    '221231', '213212', '223112', '312131', '311222', '321122', '321221', '312212', '322112', '322211',
    '212123', '212321', '232121', '111323', '131123', '131321', '112313', '132113', '132311', '211313',
    '231113', '231311', '112133', '112331', '132131', '113123', '113321', '133121', '313121', '211331',
    '231131', '213113', '213311', '213131', '311123', '311321', '331121', '312113', '312311', '332111',
    '314111', '221411', '431111', '111224', '111422', '121124', '121421', '141122', '141221', '112214',
    '112412', '122114', '122411', '142112', '142211', '241211', '221114', '413111', '241112', '134111',
    '111242', '121142', '121241', '114212', '124112', '124211', '411212', '421112', '421211', '212141',
    '214121', '412121', '111143', '111341', '131141', '114113', '114311', '411113', '411311', '113141',
    '114131', '311141', '411131', '211412', '211214', '211232', '2331112',
)


def code128_values(text):
    """글자를 Code 128 B의 기호값으로: 시작(104) + 글자들 + 검사값 + 종료(106).

    검사값 = (104 + 글자 기호값 × 자리 번호의 합)을 103으로 나눈 나머지. B 세트는 영문·숫자·기호(32~126)만 된다.
    """
    if not text:
        raise ValueError('바코드로 만들 글자가 없습니다.')
    values = []
    for place, letter in enumerate(text, 1):
        code = ord(letter)
        if code < 32 or code > 126:
            raise ValueError(f'{place}번째 글자({letter})는 바코드에 넣을 수 없습니다. 한글·특수 공백을 확인해 주세요.')
        values.append(code - 32)
    check = (START_B + sum(place * value for place, value in enumerate(values, 1))) % 103
    return [START_B] + values + [check, STOP]


def code128_bars(text):
    """그릴 막대들. {'bars': [(왼쪽 위치, 너비)], 'modules': 전체 칸 수} (단위: 가장 가는 막대 1칸)."""
    bars, at = [], 0
    for value in code128_values(text):
        for index, width in enumerate(PATTERNS[value]):
            if index % 2 == 0:
                bars.append((at, int(width)))
            at += int(width)
    return {'bars': bars, 'modules': at}


def label_text(part_no, quantity, lot_text, serial):
    """바코드에 들어가는 글자 (엑셀과 같은 형식). 시리얼은 4자리로 앞을 0으로 채운다."""
    return f'P{part_no}Q{quantity}S{lot_text}B{serial:04d}'


def line_labels(line):
    """출하리스트 한 줄 → 박스마다 라벨 한 장. 마지막 박스가 덜 차면 그 박스에는 실제 담긴 수량을 적는다."""
    row, item = line['row'], line['item']
    labels, serials = [], line['serials']
    for number, serial in enumerate(serials):
        quantity = item.box_qty
        if line['loose'] and number == len(serials) - 1 and len(serials) == line['boxes']:
            quantity = line['loose']
        text = label_text(row.part_no, quantity, line['lot_text'], serial)
        # 고객 품번은 글자로만 함께 찍는다(두 품번이 다를 때만). 바코드에는 진영 품번만 들어간다.
        label = {'part_no': row.part_no, 'part_name': item.part_name, 'quantity': quantity,
                 'customer_part_no': item.customer_part_no if item.customer_part_no != row.part_no else '',
                 'lot_text': line['lot_text'], 'serial': f'{serial:04d}', 'text': text, 'number': serial,
                 'issued': serial in line['issued'],
                 'part_filled': quantity != item.box_qty, 'barcode': None, 'problem': ''}
        try:
            label['barcode'] = code128_bars(text)
        except ValueError as error:
            label['problem'] = str(error)
        labels.append(label)
    return labels


def test_labels():
    """위치 맞추기용 견본 라벨 4장. 발행내역과 무관하고, 실제 품번·번호와 헷갈리지 않는 값만 쓴다."""
    text = label_text('TEST-LABEL', 0, '00000000', 0)
    label = {'part_no': 'TEST-LABEL', 'part_name': '위치 확인용 (실제 라벨 아님)', 'quantity': 0,
             'lot_text': '00000000', 'serial': '0000', 'text': text, 'number': 0, 'issued': True,
             'part_filled': False, 'barcode': code128_bars(text), 'problem': ''}
    return [label] * PER_SHEET


def day_labels(ship_date, items, row_ids=None, pack=False):
    """그날 출하리스트의 라벨. row_ids를 주면 그 줄만 찍는다.

    pack이 거짓이면 엑셀처럼 줄(품목)마다 새 장에서 시작하고, 참이면 빈 자리 없이 이어서 채운다.
    돌려주는 값의 rows는 화면 위쪽의 줄 고르기용, sheets는 인쇄할 장(장마다 라벨 최대 4개)이다.
    """
    ship = shipping_list(ship_date, items)
    rows, sheets, loose, count, cut = [], [], [], 0, False
    for line in ship['lines']:
        done = len(line['issued'])
        state = 'none' if not done else ('issued' if done == len(line['serials']) else 'partial')
        # 고르지 않고 열면 아직 발행하지 않은 줄만 고른다: 이미 발행한 줄은 일부러 골라야(재발행) 찍힌다
        chosen = state != 'issued' if row_ids is None else line['row'].pk in row_ids
        entry = {'line': line, 'chosen': chosen, 'count': len(line['serials']), 'reason': '', 'state': state,
                 'issued_count': done}
        rows.append(entry)
        if not line['boxes']:
            entry['reason'] = '기준정보에 박스 포장수량이 없어 라벨을 만들 수 없습니다'
            continue
        if not chosen:
            continue
        if count + line['boxes'] > MAX_LABELS:
            entry['reason'], cut = f'한 번에 {MAX_LABELS:,}장까지만 만듭니다. 이 줄은 따로 골라서 찍어 주세요', True
            continue
        labels = line_labels(line)
        count += len(labels)
        if pack:
            loose.extend(labels)
        else:
            sheets.extend(labels[at:at + PER_SHEET] for at in range(0, len(labels), PER_SHEET))
    if pack:
        sheets = [loose[at:at + PER_SHEET] for at in range(0, len(loose), PER_SHEET)]
    flat = [label for sheet in sheets for label in sheet]
    return {'rows': rows, 'sheets': sheets, 'label_count': count, 'cut': cut,
            'new_count': sum(1 for label in flat if not label['issued']),
            'reissue_count': sum(1 for label in flat if label['issued']),
            'problem_count': sum(1 for sheet in sheets for label in sheet if label['problem']),
            'part_filled_count': sum(1 for sheet in sheets for label in sheet if label['part_filled'])}


def _picked(values):
    return {int(value) for value in values if str(value).isdigit()}


def _label_page(ship_date, row_ids=(), pack=False, **more):
    query = f'?date={ship_date.isoformat()}' + ''.join(f'&row={row_id}' for row_id in sorted(row_ids))
    query += '&pack=1' if pack else ''
    query += ''.join(f'&{name}={value}' for name, value in more.items())
    return redirect(reverse('material:customer_shipping_labels') + query)


@wms_permission_required(VIEW, EDIT)
def customer_shipping_labels(request):
    """라벨 인쇄 화면. 주소의 date = 출하일, row = 고른 줄(없으면 아직 발행하지 않은 줄 전부), pack=1 = 이어서 채우기.

    print=1은 방금 발행했다는 뜻이다: 화면이 뜨면 인쇄 창을 바로 연다.
    """
    ship_date = _day(request.GET.get('date')) or timezone.localdate()
    picked = _picked(request.GET.getlist('row'))
    pack = request.GET.get('pack') == '1'
    labels = day_labels(ship_date, _items(), picked or None, pack)
    return render(request, 'material/customer_shipping_labels.html', {
        'ship_date': ship_date, 'labels': labels, 'pack': pack, 'picked': bool(picked),
        'can_edit': has_permission(request.user, EDIT), 'history': history_counts(),
        'test_labels': test_labels(),
        'prev_day': ship_date - timedelta(days=1), 'next_day': ship_date + timedelta(days=1),
        'print_now': request.GET.get('print') == '1' and labels['label_count'] and not labels['new_count'],
    })


def issue_labels(ship_date, items, row_ids, user, reissue=False):
    """고른 줄의 라벨을 발행내역에 넣는다. 돌려주는 값: (새로 발행한 수, 재발행한 수)

    이미 발행한 라벨이 섞여 있는데 reissue가 아니면 아무것도 하지 않고 ValueError. 번호가 그 사이에 다른 곳에서
    발행됐으면(동시에 두 사람이 누른 경우) 통째로 되돌리고 ValueError.
    """
    with transaction.atomic():
        labels = day_labels(ship_date, items, row_ids)
        chosen = [entry['line'] for entry in labels['rows'] if entry['chosen'] and entry['line']['serials']]
        again = sum(len(line['issued']) for line in chosen)
        if again and not reissue:
            raise ValueError(f'이미 발행한 라벨 {again}장이 들어 있습니다. 다시 찍으려면 재발행으로 확인해 주세요.')
        if labels['cut'] or labels['problem_count']:
            raise ValueError('만들 수 없는 라벨이 있습니다. 화면의 안내를 확인해 주세요.')
        now, fresh = timezone.now(), 0
        for line in chosen:
            row = line['row']
            for label in line_labels(line):
                if label['issued']:
                    continue
                CustomerShipLabel.objects.create(
                    customer=CUSTOMER, part_no=row.part_no, lot_date=row.lot_date, serial=label['number'],
                    quantity=label['quantity'], ship_date=ship_date, source='web', list_row=row,
                    issued_by=user, issued_at=now, last_printed_at=now)
                fresh += 1
            if line['issued']:
                # 엑셀로 찍었거나 뺀 줄에 남아 있던 같은 번호의 라벨을 이 줄의 것으로 묶고, 다시 찍은 횟수를 올린다
                (CustomerShipLabel.objects
                 .filter(customer=CUSTOMER, part_no=row.part_no, lot_date=row.lot_date, serial__in=line['issued'],
                         voided_at__isnull=True)
                 .update(list_row=row, reprint_count=F('reprint_count') + 1, last_printed_at=now))
        return fresh, again


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_labels_issue(request):
    """[발행하고 인쇄]: 고른 줄의 라벨을 발행내역에 넣고, 인쇄 창이 바로 열리는 화면으로 보낸다."""
    ship_date = _day(request.POST.get('date')) or timezone.localdate()
    picked = _picked(request.POST.getlist('row'))
    pack = request.POST.get('pack') == '1'
    if not picked:
        messages.error(request, '발행할 라벨을 선택해 주세요.')
        return _label_page(ship_date, pack=pack)
    try:
        fresh, again = issue_labels(ship_date, _items(), picked, request.user, request.POST.get('reissue') == '1')
    except ValueError as error:
        messages.error(request, str(error))
        return _label_page(ship_date, picked, pack)
    except IntegrityError:
        messages.error(request, '방금 다른 곳에서 같은 번호가 발행됐습니다. 번호를 다시 매겼으니 확인하고 다시 눌러 주세요.')
        return _label_page(ship_date, pack=pack)
    if not fresh and not again:
        messages.error(request, '고른 줄에 찍을 라벨이 없습니다.')
        return _label_page(ship_date, pack=pack)
    parts = ([f'새로 발행 {fresh:,}장'] if fresh else []) + ([f'재발행 {again:,}장'] if again else [])
    messages.success(request, ' · '.join(parts) + '. 발행내역에 기록했습니다.')
    return _label_page(ship_date, picked, pack, print=1)


def void_labels(ship_date, items, row_ids, user):
    """고른 줄의 발행을 취소한다. 돌려주는 값: 취소한 라벨 수. 마감한 출하일이면 ValueError.

    취소한 번호는 발행하지 않은 것으로 돌아가 그 줄이 다시 '미발행'이 되고, 다음에 같은 번호로 발행할 수 있다.
    이미 뽑은 종이 라벨은 사람이 폐기해야 한다: 폐기하지 않고 붙여 내보내면 같은 번호가 두 번 나간다.
    """
    from .shipping_close import closed_state, record_event
    if closed_state(ship_date):
        raise ValueError(f'{ship_date:%Y-%m-%d} 출하리스트는 마감되어 발행을 취소할 수 없습니다. 먼저 [마감 해제]를 해 주세요.')
    with transaction.atomic():
        labels = day_labels(ship_date, items, row_ids)
        count = 0
        for entry in labels['rows']:
            line = entry['line']
            if not entry['chosen'] or not line['issued']:
                continue
            row = line['row']
            done = void_serials(row.part_no, row.lot_date, line['issued'], user)
            if done:
                count += done
                record_event(ship_date, 'label_void',
                             f'{row.part_no} · LOT {row.lot_date:%Y-%m-%d} · 시리얼 {min(line["issued"])}~{max(line["issued"])} · {done}장',
                             user)
        return count


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_labels_void(request):
    """[발행 취소]: 고른 줄의 발행한 라벨을 취소한다."""
    ship_date = _day(request.POST.get('date')) or timezone.localdate()
    picked = _picked(request.POST.getlist('row'))
    if not picked:
        messages.error(request, '발행을 취소할 줄을 골라 주세요.')
        return _label_page(ship_date)
    try:
        count = void_labels(ship_date, _items(), picked, request.user)
    except ValueError as error:
        messages.error(request, str(error))
        return _label_page(ship_date)
    if count:
        messages.success(request, f'라벨 {count:,}장의 발행을 취소했습니다. 이미 뽑은 라벨은 폐기해 주세요. '
                                  '그 번호는 다음에 발행할 때 다시 쓰입니다.')
    else:
        messages.error(request, '고른 줄에 발행한 라벨이 없습니다.')
    return _label_page(ship_date)


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_labels_history(request):
    """엑셀 라벨 프로그램 파일을 올려 그 안의 '발행내역'을 넣는다 (이미 있는 번호는 그대로 둔다)."""
    ship_date = _day(request.POST.get('date')) or timezone.localdate()
    upload = request.FILES.get('file')
    if not upload:
        messages.error(request, '올릴 파일을 골라 주세요.')
        return _label_page(ship_date)
    try:
        workbook = openpyxl.load_workbook(upload, read_only=True, data_only=True)
        found, bad = read_label_history(workbook)
    except ValueError as error:
        messages.error(request, str(error))
        return _label_page(ship_date)
    except Exception:
        messages.error(request, '파일을 읽지 못했습니다. 엑셀 파일(.xlsm, .xlsx)인지 확인해 주세요.')
        return _label_page(ship_date)
    added, kept = save_label_history(found, request.user)
    note = f' 읽지 못한 줄 {bad:,}개는 넣지 않았습니다.' if bad else ''
    messages.success(request, f'엑셀 발행내역 {len(found):,}장 중 새로 {added:,}장을 넣었습니다 (이미 있던 것 {kept:,}장).{note}')
    return _label_page(ship_date)


@wms_permission_required(VIEW, EDIT)
def customer_shipping_labels_printer_setup(request):
    """라벨 프린터 설치 파일 받기. PC에서 한 번 실행하면 복합기가 '경신 라벨(트레이3)' 이름으로 하나 더 등록되고
    기본값이 트레이 3·라벨용지로 맞춰진다. 웹 화면은 PC의 프린터 설정을 직접 바꿀 수 없어서 파일로 내려 준다."""
    script = Path(__file__).resolve().parent / 'printer_setup' / 'label_printer_setup.bat'
    # 배치 파일은 줄 끝이 CRLF여야 윈도우 명령 창이 제대로 읽는다 (저장소에는 LF로 들어가 있을 수 있다)
    text = script.read_text(encoding='utf-8').replace('\r\n', '\n').replace('\n', '\r\n')
    response = HttpResponse(text.encode('utf-8'), content_type='application/octet-stream')
    response['Content-Disposition'] = 'attachment; filename="label_printer_setup.bat"'
    return response
