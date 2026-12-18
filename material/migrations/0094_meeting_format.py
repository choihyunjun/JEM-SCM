"""회의 양식 개편: 안건별 추진 현황, 손익 참고자료, 다음 회의 필수 보고 안건, 이전 회의 연결.

결정 사항·할 일 칸은 없앤다. 이미 적어 둔 것은 잃지 않게 그 회의의 회의록 글 끝에 옮겨 적는다(칸 삭제는 다음 번호에서).
"""
from html import escape

import django.db.models.deletion
from django.db import migrations, models


def keep_old_rows(apps, schema_editor):
    Meeting = apps.get_model('material', 'Meeting')
    Decision = apps.get_model('material', 'MeetingDecision')
    Task = apps.get_model('material', 'MeetingTask')
    for meeting in Meeting.objects.all():
        parts = []
        decisions = list(Decision.objects.filter(meeting=meeting).order_by('order', 'id'))
        if decisions:
            parts.append('<h3>결정 사항</h3><ol>' + ''.join(f'<li>{escape(d.text)}</li>' for d in decisions) + '</ol>')
        tasks = list(Task.objects.filter(meeting=meeting).order_by('order', 'id'))
        if tasks:
            lines = ''.join(
                '<tr><td>{}{}</td><td>{}</td><td>{}</td></tr>'.format(
                    escape(t.text), ' (완료)' if t.done else '', escape(t.assignee_name or '-'),
                    t.due_date.isoformat() if t.due_date else '-') for t in tasks)
            parts.append('<h3>할 일</h3><table class="mt-todo"><thead><tr><th>할 일</th><th>담당자</th><th>기한</th></tr></thead>'
                         f'<tbody>{lines}</tbody></table>')
        if parts:
            meeting.body = (meeting.body or '') + ''.join(parts)
            meeting.save(update_fields=['body'])


class Migration(migrations.Migration):

    dependencies = [
        ('material', '0093_budget_team_link'),
    ]

    operations = [
        migrations.AddField(model_name='meeting', name='kind',
                            field=models.CharField(blank=True, choices=[('', '일반 회의'), ('PNL', '손익거점회의')], max_length=10, verbose_name='양식')),
        migrations.AddField(model_name='meeting', name='site', field=models.CharField(blank=True, max_length=40, verbose_name='거점')),
        migrations.AddField(model_name='meeting', name='organizer', field=models.CharField(blank=True, max_length=60, verbose_name='소집부서')),
        migrations.AddField(model_name='meeting', name='pnl_period', field=models.CharField(blank=True, max_length=7, verbose_name='손익 대상 기간')),
        migrations.AddField(model_name='meeting', name='pnl', field=models.JSONField(blank=True, default=dict, verbose_name='손익 참고자료')),
        migrations.AddField(model_name='meeting', name='previous',
                            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                    related_name='next_meetings', to='material.meeting', verbose_name='이전 회의')),
        migrations.RenameField(model_name='meetingtopic', old_name='notes', new_name='progress'),
        migrations.AlterField(model_name='meetingtopic', name='progress', field=models.TextField(blank=True, verbose_name='진척 현황')),
        migrations.AddField(model_name='meetingtopic', name='dept', field=models.CharField(blank=True, max_length=60, verbose_name='실행부서')),
        migrations.AddField(model_name='meetingtopic', name='plan', field=models.TextField(blank=True, verbose_name='추진 계획')),
        migrations.AddField(model_name='meetingtopic', name='next_plan', field=models.TextField(blank=True, verbose_name='후속업무 진행 계획')),
        migrations.AddField(model_name='meetingtopic', name='due_date', field=models.DateField(blank=True, null=True, verbose_name='목표 일정')),
        migrations.AddField(model_name='meetingtopic', name='owner', field=models.CharField(blank=True, max_length=60, verbose_name='담당자')),
        migrations.AddField(model_name='meetingtopic', name='status',
                            field=models.CharField(blank=True, choices=[('', '미작성'), ('DOING', '진행'), ('DONE', '완료'), ('LATE', '지연')],
                                                   max_length=10, verbose_name='진행 상태')),
        migrations.AddField(model_name='meetingtopic', name='source',
                            field=models.CharField(blank=True, choices=[('', ''), ('CARRY', '이월'), ('MUST', '필수 보고')],
                                                   max_length=10, verbose_name='어디서 왔나')),
        migrations.AddField(model_name='meetingtopic', name='reported_by', field=models.CharField(blank=True, max_length=60, verbose_name='적은 사람')),
        migrations.AddField(model_name='meetingtopic', name='reported_at', field=models.DateTimeField(blank=True, null=True, verbose_name='적은 시각')),
        migrations.CreateModel(
            name='MeetingFollowup',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('order', models.PositiveIntegerField(default=0, verbose_name='순서')),
                ('title', models.CharField(max_length=200, verbose_name='안건')),
                ('dept', models.CharField(blank=True, max_length=60, verbose_name='실행부서')),
                ('meeting', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='followups', to='material.meeting')),
            ],
            options={'verbose_name': '다음 회의 보고 안건', 'verbose_name_plural': '다음 회의 보고 안건', 'ordering': ['order', 'id']},
        ),
        migrations.RunPython(keep_old_rows, migrations.RunPython.noop),
    ]
