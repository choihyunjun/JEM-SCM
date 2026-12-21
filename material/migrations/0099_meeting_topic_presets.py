from django.db import migrations, models

# 화면에서 고칠 수 있게 되기 전, 프로그램에 적혀 있던 목록
DEFAULTS = [
    ('생산부문', ['가동률 계획대비 실적', '불량률 계획대비 실적', '불량이슈 현황']),
    ('영업부문', ['릴레이 단가인하 방어 추진현황', 'RFQ 진척현황']),
    ('연구부문', ['현재 연구개발 진행 현황', '연구개발 이슈사항', '추가비용발생 안건', '양산품 개선활동 현황']),
    ('공통', ['출장 및 내방객 현황']),
]


def seed(apps, schema_editor):
    Preset = apps.get_model('material', 'MeetingTopicPreset')
    if Preset.objects.exists():
        return
    position = 0
    for group, titles in DEFAULTS:
        for title in titles:
            Preset.objects.create(group=group, title=title, position=position)
            position += 1


class Migration(migrations.Migration):

    dependencies = [
        ('material', '0098_meeting_topic_steps'),
    ]

    operations = [
        migrations.CreateModel(
            name='MeetingTopicPreset',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('group', models.CharField(max_length=60, verbose_name='부문')),
                ('title', models.CharField(max_length=200, verbose_name='안건')),
                ('position', models.PositiveIntegerField(default=0, verbose_name='순서')),
            ],
            options={
                'verbose_name': '회의 고정 안건',
                'verbose_name_plural': '회의 고정 안건',
                'ordering': ['position', 'id'],
            },
        ),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
