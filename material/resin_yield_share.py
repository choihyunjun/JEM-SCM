"""원단위 중량 관리 엑셀 「전개용」: 업체(평광)에 주는 '월별파지집계' 양식.

2026-12-29 사용자가 준 9월 파일 두 개(사내전개용·평광제공용)를 칸마다 대조해 옮긴 규칙
- 공정불량·검사불량·파지량은 비워 둔다 (그래서 ②불량중량은 0, 수지사용량 = 양품 + 런너)
- 런너중량은 사내 집계의 80%만 적는다. 생산수·양품중량은 그대로
- PA46 런너는 0 (제공용 파일에서 노랗게 칠해 0으로 둔 칸. 색은 옮기지 않는다)
- 시트 둘: 보고용(PP·PC·PC+ABS, 실매각량 'O') / 비보고용(나머지). 재질 순서·번호는 파일과 같다
- 칸 구성만 그 파일을 따르고 모양은 사내용 엑셀(resin_yield_excel)과 같은 서식을 쓴다 (2026-12-29 사용자 요청)
- 파일에 없는 재질(M/B·미분류 등)은 넣지 않고, 화면의 선택 창에서 무엇이 빠지는지 알려 준다

밖으로 나가는 파일이라 80% 계산이 드러나는 수식 대신 값만 적는다. 메일로 받아 '제한된 보기'로 열어도 합계가 보인다.
"""
from calendar import monthrange

import openpyxl
from django.utils import timezone
from openpyxl.styles import Alignment, Font

from .resin_yield_excel import (BORDER, EA, FILL_HEAD, FILL_LOSS, FILL_STRIPE, FILL_TOTAL, FILL_UNIT, FONT, KG, TOTAL_BORDER,
                                _widths)

RUNNER_RATE = 0.8
NO_RUNNER = {'PA46'}
REPORTED = ((5, 'PP'), (7, 'PC'), (8, 'PC+ABS'))
OTHERS = ((1, 'ABS'), (2, 'PA46'), (3, 'PA6'), (4, 'PA66'), (6, 'PBT'), (9, 'POM'), (10, 'PMMA'))
LISTED = {name for _, name in REPORTED + OTHERS}

CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
RIGHT = Alignment(horizontal='right', vertical='center')
FILLS = {10: FILL_UNIT, 11: FILL_LOSS}      # 수지사용량, 스크랩량


def left_out(report):
    """전개용에 들어가지 않는 재질들 (사용량 큰 순)."""
    return [g for g in report.get('by_resin') or [] if g['key'] not in LISTED]


def share_rows(report, resins):
    """[(번호, 재질, 생산수, 양품 kg, 런너 kg)] — 그 달 실적이 없는 재질도 0으로 남긴다."""
    groups = {g['key']: g for g in report.get('by_resin') or []}
    rows = []
    for no, name in resins:
        g = groups.get(name) or {'produced': 0, 'good_kg': 0, 'runner_kg': 0}
        runner = 0 if name in NO_RUNNER else round(g['runner_kg'] * RUNNER_RATE, 2)
        rows.append((no, name, round(g['produced']), round(g['good_kg'], 2), runner))
    return rows


def _put(ws, row, col, value, align=CENTER, border=BORDER, fmt=None, fill=None, **font):
    cell = ws.cell(row, col)
    cell.value, cell.alignment, cell.font = value, align, Font(**{'name': FONT, 'size': 10, **font})
    if border:
        cell.border = border
    if fmt:
        cell.number_format = fmt
    if fill:
        cell.fill = fill


def _line(ws, row, values, border=BORDER, fills=None, bold=False):
    ws.row_dimensions[row].height = 26
    for col, value in enumerate(values, 1):
        _put(ws, row, col, value, CENTER if col in (1, 2, 12, 13) else RIGHT, border,
             EA if col == 3 else KG if 4 <= col <= 11 else None, fills(col), bold=bold)


def _sheet(ws, rows, year, month, author, sold):
    for row, height in {1: 18, 2: 34, 3: 20, 4: 22, 5: 22}.items():
        ws.row_dimensions[row].height = height
    _widths(ws, [6, 12, 13, 14, 11, 11, 12, 13, 11, 15, 14, 14, 14])
    ws.sheet_view.showGridLines = False

    ws.merge_cells('A1:H2')
    _put(ws, 1, 1, f'{year}년 {month}월 런너 발생량', Alignment(vertical='center'), None, size=16, bold=True)
    for col, label, name in ((11, '작성', author), (12, '검토', None), (13, '승인', None)):   # 결재란
        _put(ws, 1, col, label, fill=FILL_STRIPE, size=9)
        _put(ws, 2, col, name)
    ws.merge_cells('A3:H3')
    _put(ws, 3, 1, f'작성일 {timezone.localdate():%Y-%m-%d}', Alignment(vertical='center'), None, size=9, color='808080')

    top = ['NO', '수지명', '생산수\n(EA)', '원재료 사용량 (kg)', None, None, None, None, None, None,
           '스크랩량 (kg)\n(②+③)', '실매각량 (kg)', '비고']
    sub = [None, None, None, '①양품중량', '공정불량', '검사불량', '②불량중량', '③런너중량', '④파지량', '수지사용량',
           None, f'({month}/1~{month}/{monthrange(year, month)[1]})', None]
    for row, labels in ((4, top), (5, sub)):
        for col, label in enumerate(labels, 1):
            _put(ws, row, col, label, fill=FILL_HEAD, bold=True, color='FFFFFF')
    for area in ('A4:A5', 'B4:B5', 'C4:C5', 'D4:J4', 'K4:K5', 'M4:M5'):
        ws.merge_cells(area)

    line = 6
    for no, name, produced, good, runner in rows:
        stripe = FILL_STRIPE if line % 2 else None
        _line(ws, line, [no, name, produced, good, None, None, 0, runner, None, round(good + runner, 2), runner,
                         'O' if sold else None, None], fills=lambda col: FILLS.get(col, stripe))
        line += 1
    good, runner = round(sum(r[3] for r in rows), 2), round(sum(r[4] for r in rows), 2)
    _line(ws, line, ['합  계', None, sum(r[2] for r in rows), good, 0, 0, 0, runner, 0, round(good + runner, 2), runner, None, None],
          TOTAL_BORDER, lambda col: FILL_TOTAL, bold=True)
    ws.merge_cells(start_row=line, start_column=1, end_row=line, end_column=2)

    ws.print_area = f'A1:M{line}'
    ws.page_setup.orientation, ws.page_setup.paperSize = 'landscape', ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.43
    ws.print_options.horizontalCentered = True


def build_share_workbook(report, year, month, author=''):
    wb = openpyxl.Workbook()
    wb.properties.creator = author or 'JEM'
    ws = wb.active
    ws.title = '월별파지집계 (보고용)'
    _sheet(ws, share_rows(report, REPORTED), year, month, author, sold=True)
    _sheet(wb.create_sheet('월별파지집계 (비보고용)'), share_rows(report, OTHERS), year, month, author, sold=False)
    return wb
