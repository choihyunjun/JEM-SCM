"""[업무포털 > 경영관리] 예산 관리: 엑셀로 올린 기초 예산에서 절감 목표와 사용 금액을 빼 남은 예산을 본다."""
import io

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from orders.models import UserProfile
from .budget import MISSED, OVER, SAVED, WITHIN, build_report, status_of
from .models import BudgetLine, BudgetSpend

HEAD = ['구분', '자금코드', '계정NO', '계정명', '세목NO', '세목명', '세부항목-1', '세부항목-2', '예산관리본부', '예산관리팀']
ROWS = [
    # 구분, 자금코드, 계정NO, 계정명, 세목NO, 세목명, 세부1, 세부2, 달마다 금액
    ('예산관리제외항목', '잡급', '50400-1', '잡급', '53300-1', '잡급', '사내소사장', '', 1000000.4),
    ('', '소모품', 53000, '소모품(제)', 53002, '소모품(구매)', '일반소모품', '', 300000),
    ('', '수수료', 53100, '지급수수료(제)', 53104, '프로그램유지', 'AI 구독', '', None),
    ('', '수수료', 53100, '지급수수료(제)', 53105, '지급수수료(제)-기타', 'ERP서버임대', '', 100000),
]


def workbook(rows=ROWS, year=27):
    """배포 양식과 같은 모양: 2줄 띄우고 머리글, B열부터, 맨 아래 합계 줄."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet['B1'] = f'20{year}년 경비 예산'
    head = HEAD + [f'{year}.{month}월(예상)' for month in range(1, 13)] + [f'{year}년예산합계']
    for column, name in enumerate(head, start=2):
        sheet.cell(row=3, column=column, value=name)
    for index, row in enumerate(rows, start=4):
        for column, value in enumerate(list(row[:8]) + ['전략기획', '생산기획'] + [row[8]] * 12, start=2):
            sheet.cell(row=index, column=column, value=value)
    sheet.cell(row=4 + len(rows), column=4, value='합계')
    sheet.cell(row=4 + len(rows), column=12, value=999)
    data = io.BytesIO()
    book.save(data)
    return SimpleUploadedFile('budget.xlsx', data.getvalue())


def person(username, **perms):
    user = User.objects.create_user(username, password='x')
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.role, profile.account_type = 'STAFF', 'INTERNAL'
    profile.department = '생산기획팀'                     # 시험용 엑셀의 예산관리팀('생산기획')과 같은 팀
    for name, value in perms.items():
        setattr(profile, name, value)
    profile.save()
    return user


class BudgetTests(TestCase):
    def setUp(self):
        self.editor = person('editor', can_budget_view=True, can_budget_edit=True)
        self.viewer = person('viewer', can_budget_view=True)
        self.outsider = person('outsider', can_wms_stock_view=True)
        self.client.force_login(self.editor)
        self.url = reverse('material:budget')

    def upload(self, **kwargs):
        return self.client.post(reverse('material:budget_upload'), {'file': workbook(**kwargs)}, follow=True)

    def line(self, detail):
        return BudgetLine.objects.get(detail1=detail)

    def row(self, detail):
        report = build_report(2027)
        return next(row for row in report['managed'] + report['excluded'] if row['line'].detail1 == detail)

    def test_upload_reads_the_distributed_sheet(self):
        response = self.upload()
        self.assertContains(response, '2027년 예산 4줄을 올렸습니다')
        self.assertEqual(BudgetLine.objects.count(), 4)                      # 합계 줄은 예산 줄이 아니다
        outsourced = self.line('사내소사장')
        self.assertTrue(outsourced.excluded)
        self.assertEqual(outsourced.plan, [1000000] * 12)                    # 소수는 원 단위로 반올림
        self.assertEqual((outsourced.year, outsourced.team, outsourced.account_no), (2027, '생산기획', '50400-1'))
        self.assertEqual(self.line('일반소모품').account_no, '53000')         # 숫자로 든 계정NO는 글자로
        self.assertEqual(self.line('AI 구독').plan, [0] * 12)
        report = build_report(2027)
        self.assertEqual(report['total']['budget'], 300000 * 12 + 100000 * 12)   # 제외 항목은 합계에 넣지 않는다
        self.assertEqual(report['excluded_total']['budget'], 12000000)
        self.assertEqual(report['blank_count'], 1)

    def test_spending_and_saving_target_reduce_what_is_left(self):
        self.upload()
        line = self.line('일반소모품')                                         # 기초 예산 3,600,000
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '600,000'})
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-03-05', 'amount': '1,000,000', 'note': '토너'})
        row = self.row('일반소모품')
        self.assertEqual((row['budget'], row['target'], row['working'], row['used'], row['left']),
                         (3600000, 600000, 3000000, 1000000, 2000000))
        self.assertEqual(row['status'], WITHIN)
        self.assertEqual(row['months'][2], {'month': 3, 'plan': 300000, 'used': 1000000, 'gap': -700000, 'gap_text': '△700,000'})    # 예산 잔액 = 월 예산 − 집행액
        self.assertEqual(BudgetSpend.objects.get().user, self.editor)

        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-04-01', 'amount': '2500000'})
        self.assertEqual((self.row('일반소모품')['left'], self.row('일반소모품')['status']), (-500000, MISSED))   # 실행 예산은 넘고 기초 예산은 안 넘음
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-05-01', 'amount': '200000'})
        self.assertEqual(self.row('일반소모품')['status'], OVER)

        page = self.client.get(self.url, {'year': 2027})
        self.assertContains(page, '예산 초과')
        self.assertEqual(page.context['report']['total']['used'], 3700000)
        self.assertEqual(page.context['report']['alerts'], 1)
        self.assertContains(self.client.get(self.url, {'year': 2027, 'tab': 'spend'}), '토너')

        spend = BudgetSpend.objects.get(note='토너')
        self.client.post(reverse('material:budget_spend_delete', args=[spend.pk]))
        self.assertEqual(self.row('일반소모품')['used'], 2700000)

    def test_saving_spending_leaves_a_comment_text_to_copy_once(self):
        self.upload()
        line = self.line('일반소모품')                                         # 월 예산 300,000
        page = self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-03-05', 'amount': '100,000'}, follow=True)
        account = line.account_name.replace('(제)', '').replace('(판)', '').strip()
        text = f'{line.account_no} {account}(일반소모품)' + '\n3월예산 : 300,000\n실적 : 100,000\n잔액 : 200,000'
        self.assertEqual(page.context['copy_text'], text)
        self.assertContains(page, 'id="bgCopyText"')
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-03-20', 'amount': '500,000'})
        self.assertTrue(self.client.session['budget_copy_text'].endswith('실적 : 600,000\n잔액 : △300,000'))
        self.assertTrue(self.client.get(self.url).context['copy_text'])                 # 저장 뒤 처음 연 화면에서만 복사
        self.assertEqual(self.client.get(self.url).context['copy_text'], '')
        self.assertNotContains(self.client.get(self.url), 'id="bgCopyText"')

    def test_each_spending_row_has_a_copy_button_with_its_month_text(self):
        self.upload()
        line = self.line('일반소모품')
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-03-05', 'amount': '100,000'})
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-05-05', 'amount': '50,000'})
        page = self.client.get(self.url)
        march, may = sorted(page.context['spends'], key=lambda spend: spend.used_on)
        self.assertTrue(march.copy_text.endswith('3월예산 : 300,000\n실적 : 100,000\n잔액 : 200,000'))
        self.assertTrue(may.copy_text.endswith('5월예산 : 300,000\n실적 : 50,000\n잔액 : 250,000'))
        self.assertContains(page, 'data-copy="', count=4)                     # 장부의 펼친 줄 + 사용 내역 탭
        self.assertContains(page, '>삭제</button>')
        self.assertNotContains(page, '>지우기</button>')

    def test_entered_spending_can_be_corrected_and_removed_from_the_ledger(self):
        self.upload()
        line = self.line('일반소모품')
        url = reverse('material:budget_spend')
        self.client.post(url, {'line': line.pk, 'used_on': '2027-01-05', 'amount': '500,000', 'note': '잘못 넣음'})
        spend = BudgetSpend.objects.get()
        page = self.client.get(self.url, {'year': 2027, 'open': line.pk})
        self.assertContains(page, f'data-spend="{spend.pk}"')                 # 장부의 펼친 줄에 그 줄의 사용 내역과 수정 단추
        self.assertEqual(self.row('일반소모품')['spends'], [spend])

        response = self.client.post(url, {'spend': spend.pk, 'used_on': '2027-02-10', 'amount': '50,000', 'note': '토너'})
        self.assertRedirects(response, f'{self.url}?year=2027&open={line.pk}')  # 고친 줄을 펼친 채로 돌아온다
        spend.refresh_from_db()
        self.assertEqual((spend.used_on.isoformat(), spend.amount, spend.note, spend.user), ('2027-02-10', 50000, '토너', self.editor))
        self.assertEqual((BudgetSpend.objects.count(), self.row('일반소모품')['used']), (1, 50000))

        self.client.post(url, {'spend': spend.pk, 'used_on': '2026-02-10', 'amount': '70,000'})     # 다른 해 날짜로는 못 고친다
        self.client.post(url, {'spend': spend.pk, 'used_on': '2027-02-10', 'amount': ''})
        spend.refresh_from_db()
        self.assertEqual(spend.amount, 50000)

        self.client.force_login(self.viewer)                                   # 조회만 되는 사람은 고치지도 지우지도 못한다
        self.client.post(url, {'spend': spend.pk, 'used_on': '2027-02-10', 'amount': '1'})
        self.client.post(reverse('material:budget_spend_delete', args=[spend.pk]), {'tab': ''})
        spend.refresh_from_db()
        self.assertEqual(spend.amount, 50000)
        self.assertNotContains(self.client.get(self.url, {'year': 2027}), 'data-spend=')

        self.client.force_login(self.editor)
        response = self.client.post(reverse('material:budget_spend_delete', args=[spend.pk]), {'tab': ''})
        self.assertRedirects(response, f'{self.url}?year=2027&open={line.pk}')
        self.assertFalse(BudgetSpend.objects.exists())

    def test_status_rules(self):
        self.assertEqual(status_of(100, 0, 100), '')            # 목표가 없으면 예산 안에서는 상태를 적지 않는다
        self.assertEqual(status_of(100, 0, 101), OVER)
        self.assertEqual(status_of(100, 20, 80), WITHIN)
        self.assertEqual(status_of(100, 20, 81), MISSED)
        self.assertEqual(status_of(0, 0, 1), OVER)              # 예산 없는 줄에 쓰면 초과

    def test_wrong_input_is_refused(self):
        self.upload()
        line = self.line('ERP서버임대')                                        # 기초 예산 1,200,000
        spend, target = reverse('material:budget_spend'), reverse('material:budget_target')
        self.client.post(spend, {'line': line.pk, 'used_on': '2026-12-17', 'amount': '1000'})   # 다른 해 날짜
        self.client.post(spend, {'line': line.pk, 'used_on': '2027-01-10', 'amount': '천원'})
        self.client.post(spend, {'line': line.pk, 'used_on': '2027-01-10', 'amount': '0'})
        self.client.post(spend, {'line': line.pk, 'used_on': '', 'amount': '1000'})
        self.assertFalse(BudgetSpend.objects.exists())
        self.client.post(target, {'line': line.pk, 'amount': '1,200,001'})                      # 기초 예산보다 큰 목표
        self.client.post(target, {'line': line.pk, 'amount': '-1'})
        line.refresh_from_db()
        self.assertEqual(line.saving_target, 0)
        response = self.client.post(reverse('material:budget_upload'), {'file': SimpleUploadedFile('a.xlsx', b'not excel')}, follow=True)
        self.assertContains(response, '읽지 못했습니다')

    def test_uploading_again_keeps_spending_and_targets(self):
        self.upload()
        line = self.line('일반소모품')
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '600000'})
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-01-02', 'amount': '50000'})
        server = self.line('ERP서버임대')
        self.client.post(reverse('material:budget_spend'), {'line': server.pk, 'used_on': '2027-01-02', 'amount': '70000'})

        changed = [ROWS[0], ROWS[1][:8] + (400000,), ROWS[2]]                 # 소모품 금액 변경, ERP서버임대는 빠짐
        response = self.upload(rows=changed)
        self.assertContains(response, '예산 0으로 남겼습니다')
        line.refresh_from_db()
        self.assertEqual((line.plan[0], line.saving_target, line.spends.count()), (400000, 600000, 1))
        server.refresh_from_db()
        self.assertEqual((sum(server.plan), server.spends.count()), (0, 1))   # 사용 내역이 있어 지우지 않는다
        self.assertEqual(BudgetLine.objects.count(), 4)
        self.upload(rows=changed[:2])
        self.assertFalse(BudgetLine.objects.filter(detail1='AI 구독').exists())   # 사용 내역이 없는 줄은 지운다

    def test_closing_a_line_confirms_what_is_left_as_saving(self):
        self.upload()
        line = self.line('ERP서버임대')                                        # 기초 예산 1,200,000
        close = reverse('material:budget_close')
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '1,200,000'})   # 전액 절감
        response = self.client.post(close, {'line': line.pk}, follow=True)
        self.assertContains(response, '절감 확정 1,200,000원')
        row = self.row('ERP서버임대')
        self.assertEqual((row['closed'], row['saved'], row['left'], row['status']), (True, 1200000, 0, SAVED))
        self.assertEqual(self.line('ERP서버임대').closed_by, self.editor)
        self.assertEqual(response.context['report']['total']['saved'], 1200000)
        self.assertNotContains(response, f'data-line="{line.pk}" data-budget="1200000" data-target="1200000" data-left="1200000"')

        # 마감한 줄은 사용 입력·절감 목표 변경이 막힌다
        refused = self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-02-01', 'amount': '1000'}, follow=True)
        self.assertContains(refused, '마감한 줄입니다')
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '0'})
        self.assertEqual((BudgetSpend.objects.count(), self.line('ERP서버임대').saving_target), (0, 1200000))

        # 마감 취소하면 다시 넣을 수 있다
        self.client.post(close, {'line': line.pk, 'action': 'open'})
        row = self.row('ERP서버임대')
        self.assertEqual((row['closed'], row['saved'], row['left']), (False, 0, 0))
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '500,000'})
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-02-01', 'amount': '900,000'})

        # 일부만 쓰고 마감: 남은 300,000이 확정액, 목표 500,000에는 못 미침. 넣은 내역도 못 고친다
        self.client.post(close, {'line': line.pk})
        row = self.row('ERP서버임대')
        self.assertEqual((row['saved'], row['left'], row['status']), (300000, 0, MISSED))
        spend = BudgetSpend.objects.get()
        self.client.post(reverse('material:budget_spend'), {'spend': spend.pk, 'used_on': '2027-02-01', 'amount': '1'})
        self.client.post(reverse('material:budget_spend_delete', args=[spend.pk]))
        self.assertEqual(BudgetSpend.objects.get().amount, 900000)

    def test_saving_target_by_rate_or_lump_sum(self):
        self.upload()
        target = reverse('material:budget_target')
        supplies, server = self.line('일반소모품'), self.line('ERP서버임대')   # 기초 예산 3,600,000 / 1,200,000

        # 비율: 기초 예산의 2.5%
        self.client.post(target, {'line': supplies.pk, 'kind': 'RATE', 'rate': '2.5'})
        row = self.row('일반소모품')
        self.assertEqual((row['target'], row['working'], row['target_note']), (90000, 3510000, '2.5%'))
        self.assertEqual(row['months'][0]['plan'], 300000)                    # 월별 예산은 그대로

        # 일시납: 다달이 100,000씩 낼 것을 3월에 1,000,000으로 한 번에 → 200,000 절감, 예산은 3월 한 칸에
        response = self.client.post(target, {'line': server.pk, 'kind': 'LUMP', 'lump': '1,000,000', 'lump_month': '3'}, follow=True)
        self.assertContains(response, '일시납 3월')
        row = self.row('ERP서버임대')
        self.assertEqual((row['target'], row['working'], row['plan_total']), (200000, 1000000, 1000000))
        self.assertEqual([month['plan'] for month in row['months']], [0, 0, 1000000] + [0] * 9)
        self.client.post(reverse('material:budget_spend'), {'line': server.pk, 'used_on': '2027-03-10', 'amount': '1,000,000'})
        row = self.row('ERP서버임대')
        self.assertEqual((row['left'], row['status'], row['cells'][2]['over']), (0, WITHIN, False))

        # 틀린 값은 받지 않는다
        for data in ({'kind': 'RATE', 'rate': '0'}, {'kind': 'RATE', 'rate': '101'}, {'kind': 'RATE', 'rate': 'abc'},
                     {'kind': 'LUMP', 'lump': '2,000,000', 'lump_month': '3'}, {'kind': 'LUMP', 'lump': '500,000', 'lump_month': '13'},
                     {'kind': 'LUMP', 'lump': '', 'lump_month': '3'}):
            self.client.post(target, {'line': server.pk, **data})
        self.assertEqual((self.line('ERP서버임대').saving_target, self.line('ERP서버임대').lump_month), (200000, 3))

        # 예산을 다시 올리면 비율·일시납 목표는 새 예산으로 다시 계산된다
        self.upload(rows=[ROWS[0], ROWS[1][:8] + (600000,), ROWS[2], ROWS[3][:8] + (150000,)])
        self.assertEqual(self.line('일반소모품').saving_target, 180000)          # 7,200,000 × 2.5%
        self.assertEqual(self.line('ERP서버임대').saving_target, 800000)         # 1,800,000 − 1,000,000

        # 금액 방식으로 0을 넣으면 방식도 함께 지워진다
        self.client.post(target, {'line': supplies.pk, 'amount': '0'})
        supplies.refresh_from_db()
        self.assertEqual((supplies.saving_target, supplies.target_kind, supplies.target_rate), (0, '', 0))

    def test_people_see_and_enter_only_their_own_team(self):
        self.upload()
        line = self.line('일반소모품')
        other = person('other', can_budget_view=True, can_budget_edit=True, department='영업팀')
        nobody = person('nobody', can_budget_view=True, can_budget_edit=True, department='')
        boss = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        BudgetLine.objects.create(year=2027, team='영업', account_name='접대비', item_name='접대비', detail1='영업접대', plan=[50000] * 12)

        page = self.client.get(self.url, {'year': 2027})                     # 생산기획팀 사람: 영업 예산은 안 보인다
        self.assertContains(page, '일반소모품')
        self.assertNotContains(page, '영업접대')
        self.assertEqual(page.context['report']['total']['budget'], 300000 * 12 + 100000 * 12)
        self.assertNotContains(self.client.get(self.url, {'year': 2027, 'team': '영업'}), '영업접대')   # 주소로 팀을 바꿔도 안 된다

        self.client.force_login(other)                                       # 영업팀 사람: 자기 팀만, 남의 줄은 못 건드린다
        page = self.client.get(self.url, {'year': 2027})
        self.assertContains(page, '영업접대')
        self.assertNotContains(page, '일반소모품')
        refused = self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-02-01', 'amount': '1000'}, follow=True)
        self.assertContains(refused, '다른 팀 예산입니다')
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '1000'})
        self.client.post(reverse('material:budget_close'), {'line': line.pk})
        self.assertContains(self.upload(), '다른 팀 예산이 들어 있는 파일입니다')
        line.refresh_from_db()
        self.assertEqual((BudgetSpend.objects.count(), line.saving_target, line.closed_at), (0, 0, None))

        self.client.force_login(nobody)                                      # 부서가 없는 사람: 아무 예산도 안 보인다
        page = self.client.get(self.url, {'year': 2027})
        self.assertContains(page, '내 계정에 부서가 없어')
        self.assertNotContains(page, '일반소모품')

        self.client.force_login(boss)                                        # 관리자: 모든 팀
        page = self.client.get(self.url, {'year': 2027})
        self.assertContains(page, '일반소모품')
        self.assertContains(page, '영업접대')
        self.assertEqual(page.context['teams'], ['생산기획', '영업'])

    def test_only_permitted_people_get_in(self):
        self.upload()
        line = self.line('일반소모품')
        self.assertContains(self.client.get(self.url), 'collapseManagement')      # 왼쪽 메뉴의 경영관리 묶음

        self.client.force_login(self.outsider)                                    # 재고 조회 권한만 있는 직원
        self.assertNotContains(self.client.get(reverse('material:production_main')), 'collapseManagement')
        self.assertEqual(self.client.get(self.url).status_code, 302)

        self.client.force_login(self.viewer)
        page = self.client.get(self.url, {'year': 2027})
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, '사용 입력</button>')
        self.assertNotContains(page, '예산 엑셀 올리기')
        self.client.post(reverse('material:budget_spend'), {'line': line.pk, 'used_on': '2027-01-02', 'amount': '50000'})
        self.client.post(reverse('material:budget_target'), {'line': line.pk, 'amount': '1000'})
        self.client.post(reverse('material:budget_upload'), {'file': workbook(rows=ROWS[:1])})
        line.refresh_from_db()
        self.assertEqual((BudgetSpend.objects.count(), line.saving_target, BudgetLine.objects.count()), (0, 0, 4))

    def test_admin_links_a_differently_named_team_to_a_department_or_a_person(self):
        self.upload()
        molding = BudgetLine.objects.create(year=2027, team='생산2(성형)', account_name='수선비', item_name='수선비', detail1='성형기수리', plan=[70000] * 12)
        molder = person('molder', can_budget_view=True, can_budget_edit=True, department='성형팀')
        chief = person('chief', can_budget_view=True, can_budget_edit=True, department='임원실')
        boss = User.objects.create_superuser('boss2', 'boss2@example.com', 'x')
        links = reverse('material:budget_links')
        spend = lambda: self.client.post(reverse('material:budget_spend'), {'line': molding.pk, 'used_on': '2027-02-01', 'amount': '1000'}, follow=True)

        self.client.force_login(molder)                                      # 이름이 달라 아직 안 보인다
        self.assertNotContains(self.client.get(self.url, {'year': 2027}), '성형기수리')
        self.assertNotContains(self.client.get(self.url, {'year': 2027}), 'id="bgLinks"')
        self.assertEqual(self.client.post(links, {'team': ['생산2(성형)'], 'dept_0': ['성형팀']}).status_code, 403)   # 관리자만 바꾼다
        spend()
        self.assertEqual(BudgetSpend.objects.count(), 0)

        self.client.force_login(boss)                                        # 관리자가 부서와 사람을 이어 준다
        page = self.client.get(self.url, {'year': 2027})
        self.assertContains(page, 'id="bgLinks"')
        teams = [row['team'] for row in page.context['link_rows']]
        self.assertEqual(teams, ['생산2(성형)', '생산기획'])
        self.client.post(links, {'team': teams, 'dept_0': ['성형팀', '없는부서'], 'user_0': [str(chief.pk), '999999'], 'year': '2027'})
        row = self.client.get(self.url, {'year': 2027}).context['link_rows'][0]
        self.assertEqual([d['name'] for d in row['departments'] if d['on']], ['성형팀'])
        self.assertEqual([p['id'] for p in row['people'] if p['on']], [chief.pk])

        for user in (molder, chief):                                         # 부서로 이은 사람, 따로 지정한 사람 모두 보고 넣는다
            self.client.force_login(user)
            page = self.client.get(self.url, {'year': 2027})
            self.assertContains(page, '성형기수리')
            self.assertNotContains(page, '일반소모품')
            spend()
        self.assertEqual(BudgetSpend.objects.filter(line=molding).count(), 2)

        self.client.force_login(boss)                                        # 연결을 지우면 다시 안 보인다
        self.client.post(links, {'team': teams})
        self.client.force_login(molder)
        self.assertNotContains(self.client.get(self.url, {'year': 2027}), '성형기수리')
