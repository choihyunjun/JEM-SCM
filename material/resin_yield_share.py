"""원단위 중량 관리 엑셀 「전개용」: 업체(평광)에 주는 '월별파지집계' 양식.

2026-12-29 사용자가 준 9월 파일 두 개(사내전개용·평광제공용)를 칸마다 대조해 옮긴 규칙
- 공정불량·검사불량·파지량은 비워 둔다 (그래서 ②불량중량은 0, 수지사용량 = 양품 + 런너)
- 런너중량은 사내 집계의 80%만 적는다. 생산수·양품중량은 그대로
- PA46 런너는 0 (제공용 파일에서 노랗게 칠해 0으로 둔 칸)
- 시트 둘: 보고용(PP·PC·PC+ABS, 실매각량 'O') / 비보고용(나머지). 재질 순서·번호는 파일과 같다
- 파일에 없는 재질(M/B·미분류 등)은 넣지 않고, 화면의 선택 창에서 무엇이 빠지는지 알려 준다

밖으로 나가는 파일이라 80% 계산이 드러나는 수식 대신 값만 적는다. 메일로 받아 '제한된 보기'로 열어도 합계가 보인다.
"""
from calendar import monthrange

import openpyxl
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

RUNNER_RATE = 0.8
NO_RUNNER = {'PA46'}
REPORTED = ((5, 'PP'), (7, 'PC'), (8, 'PC+ABS'))
OTHERS = ((1, 'ABS'), (2, 'PA46'), (3, 'PA6'), (4, 'PA66'), (6, 'PBT'), (9, 'POM'), (10, 'PMMA'))
LISTED = {name for _, name in REPORTED + OTHERS}

FONT = '맑은 고딕'
THIN, DOUBLE = Side(style='thin'), Side(style='double')
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEAD_END = Border(left=THIN, right=THIN, top=THIN, bottom=DOUBLE)
SCRAP_FILL = PatternFill('solid', start_color='B7DEE8', end_color='B7DEE8')
MARK_FILL = PatternFill('solid', start_color='FFFF00', end_color='FFFF00')
CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
MIDDLE = Alignment(vertical='center')
EA = '_-* #,##0_-;\\-* #,##0_-;_-* "-"_-;_-@_-'
KG = '_-* #,##0.00_-;\\-* #,##0.00_-;_-* "-"_-;_-@_-'
WIDTHS = {'A': 5, 'B': 12.3, 'C': 13.2, 'D': 17.3, 'E': 17.3, 'F': 17.3, 'G': 17.3, 'H': 17.3, 'I': 17.3, 'J': 17.3,
          'K': 17.2, 'L': 13.5, 'M': 13}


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


def _put(ws, ref, value, align=CENTER, border=BOX, fmt=None, fill=None, size=11, bold=False):
    cell = ws[ref]
    cell.value, cell.alignment, cell.font = value, align, Font(name=FONT, size=size, bold=bold)
    if border:
        cell.border = border
    if fmt:
        cell.number_format = fmt
    if fill:
        cell.fill = fill


def _sheet(ws, rows, year, month, author, sold):
    for col, width in WIDTHS.items():
        ws.column_dimensions[col].width = width
    for row, height in {1: 20, 2: 41.25, 3: 18, 4: 20, 5: 20}.items():
        ws.row_dimensions[row].height = height
    ws.sheet_view.showGridLines = False

    ws.merge_cells('A1:H2')
    _put(ws, 'A1', f'{year}년 {month}월 런너 발생량', Alignment(vertical='center'), None, size=18, bold=True)
    for col, label, name in (('K', '작성', author), ('L', '검토', None), ('M', '승인', None)):   # 결재란
        _put(ws, f'{col}1', label)
        _put(ws, f'{col}2', name)
    _put(ws, 'J3', timezone.localdate(), Alignment(horizontal='right', vertical='center'), None, fmt='yyyy-mm-dd')

    for col, label in (('A', 'NO'), ('B', '수지명'), ('C', '생산수'), ('K', '스크랩량(kg)\n(②+③)'), ('M', '비 고')):
        _put(ws, f'{col}4', label, border=HEAD_END)      # 합친 칸의 테두리는 첫 칸 것을 따른다
        ws.merge_cells(f'{col}4:{col}5')
    for col in 'DEFGHIJ':
        _put(ws, f'{col}4', '원재료 사용량(kg)' if col == 'D' else None)
    ws.merge_cells('D4:J4')
    for col, label in zip('DEFGHIJ', ('①양품중량', '공정불량', '검사불량', '②불량중량', '③런너중량', '④파지량', '수지사용량(kg)')):
        _put(ws, f'{col}5', label, border=HEAD_END)
    _put(ws, 'L4', '실매각량(kg)')
    _put(ws, 'L5', f'({month}/1~{month}/{monthrange(year, month)[1]})', border=HEAD_END)

    line = 6
    for no, name, produced, good, runner in rows:
        ws.row_dimensions[line].height = 33.75
        _put(ws, f'A{line}', no)
        _put(ws, f'B{line}', name, MIDDLE)
        _put(ws, f'C{line}', produced, MIDDLE, fmt=EA)
        for col, value in zip('DEFGHIJK', (good, None, None, 0, runner, None, round(good + runner, 2), runner)):
            fill = SCRAP_FILL if col == 'K' else MARK_FILL if col == 'H' and name in NO_RUNNER else None
            _put(ws, f'{col}{line}', value, MIDDLE, fmt=KG, fill=fill)
        _put(ws, f'L{line}', 'O' if sold else None)
        _put(ws, f'M{line}', None)
        line += 1

    ws.row_dimensions[line].height = 33.75
    good, runner = round(sum(r[3] for r in rows), 2), round(sum(r[4] for r in rows), 2)
    _put(ws, f'A{line}', '합   계')
    _put(ws, f'B{line}', None)
    ws.merge_cells(f'A{line}:B{line}')
    _put(ws, f'C{line}', sum(r[2] for r in rows), MIDDLE, fmt=EA)
    for col, value in zip('DEFGHIJK', (good, 0, 0, 0, runner, 0, round(good + runner, 2), runner)):
        _put(ws, f'{col}{line}', value, MIDDLE, fmt=KG)
    _put(ws, f'L{line}', None)
    _put(ws, f'M{line}', None)

    ws.print_area = f'A1:M{line}'
    ws.page_setup.orientation, ws.page_setup.paperSize = 'landscape', ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.43


def build_share_workbook(report, year, month, author=''):
    wb = openpyxl.Workbook()
    wb.properties.creator = author or 'JEM'
    ws = wb.active
    ws.title = '월별파지집계 (보고용)'
    _sheet(ws, share_rows(report, REPORTED), year, month, author, sold=True)
    _sheet(wb.create_sheet('월별파지집계 (비보고용)'), share_rows(report, OTHERS), year, month, author, sold=False)
    return wb
