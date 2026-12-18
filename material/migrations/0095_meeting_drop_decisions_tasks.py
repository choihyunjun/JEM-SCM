"""회의의 결정 사항·할 일 칸을 없앤다. 적혀 있던 내용은 0094에서 회의록 글로 옮겼다."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('material', '0094_meeting_format'),
    ]

    operations = [
        migrations.DeleteModel(name='MeetingDecision'),
        migrations.DeleteModel(name='MeetingTask'),
    ]
