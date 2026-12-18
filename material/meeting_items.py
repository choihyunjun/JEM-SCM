"""[업무포털] 회의의 줄 단위 칸: 안건, 다음 회의 필수 보고 안건, 외부 참석자.

작성 화면은 안건과 외부 참석자를 한 덩어리(JSON)로 보내고, 여기서 걸러서 저장한다.
안건의 추진 현황(추진 계획·진척·후속 계획·일정·담당자·상태)과 다음 회의 필수 보고 안건은 참석자가 보기 화면에서 적으므로
(material/meeting_live.py), 작성 화면에서 저장할 때는 안건을 번호(id)로 찾아 제목·실행부서만 고친다.
"""
import json

from .models import MeetingFollowup, MeetingGuest, MeetingTopic

MAX_ROWS = 60

# 필수 안건: 안건 주제 칸에서 골라 넣는 목록 (부문, 안건들). 목록에 없는 안건은 지금처럼 직접 적는다.
REQUIRED_TOPICS = [
    ('생산부문', ['가동률 계획대비 실적', '불량률 계획대비 실적', '불량이슈 현황']),
    ('영업부문', ['릴레이 단가인하 방어 추진현황', 'RFQ 진척현황']),
    ('연구부문', ['현재 연구개발 진행 현황', '연구개발 이슈사항', '추가비용발생 안건', '양산품 개선활동 현황']),
    ('공통', ['출장 및 내방객 현황']),
]


def required_topic_items():
    """화면의 공용 검색 기능에 넘길 모양: [{code: 안건, name: 부문}]"""
    return [{'code': title, 'name': group} for group, titles in REQUIRED_TOPICS for title in titles]


def _text(value, limit):
    return str(value or '').strip()[:limit]


def posted_rows(raw):
    """작성 화면이 보낸 칸 내용을 걸러 낸다. 빈 줄은 버린다. 알 수 없는 모양이면 빈 것으로 본다."""
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    def listed(name):
        rows = data.get(name)
        return [row for row in rows[:MAX_ROWS] if isinstance(row, dict)] if isinstance(rows, list) else []

    topics = []
    for row in listed('topics'):
        title, dept = _text(row.get('title'), 200), _text(row.get('dept'), 60)
        if title or dept:
            topics.append({'id': row.get('id') if isinstance(row.get('id'), int) else None, 'title': title or '(제목 없음)', 'dept': dept})
    followups = [] if 'followups' in data else None                # 작성 화면은 보내지 않는다(보기 화면에서 고친다). None이면 그대로 둔다
    for row in listed('followups'):
        title, dept = _text(row.get('title'), 200), _text(row.get('dept'), 60)
        if title:
            followups.append({'title': title, 'dept': dept})
    guests = []
    for row in listed('guests'):
        guest = {'company': _text(row.get('company'), 60), 'name': _text(row.get('name'), 40), 'title': _text(row.get('title'), 40)}
        if guest['company'] or guest['name']:
            guests.append(guest)
    return {'topics': topics, 'followups': followups, 'guests': guests}


def guest_label(guest):
    """'홍길동 부장 (경신)' 모양. guest는 dict나 MeetingGuest."""
    get = guest.get if isinstance(guest, dict) else lambda key: getattr(guest, key)
    who = ' '.join(part for part in (get('name'), get('title')) if part)
    if who and get('company'):
        return f"{who} ({get('company')})"
    return who or get('company')


def guest_text(rows):
    """메일·인쇄에 쓰는 외부 참석자 글."""
    return ', '.join(guest_label(guest) for guest in rows['guests'])[:1000]


def agenda_text(rows):
    """소집 메일·찾기에 쓰는 안건 글: 안건 제목을 한 줄씩."""
    return '\n'.join(topic['title'] for topic in rows['topics'])


def save_rows(meeting, rows):
    """칸 내용을 저장한다. 안건은 번호로 찾아 고치므로 참석자가 적어 둔 추진 현황은 그대로 남는다."""
    existing = {topic.pk: topic for topic in meeting.topics.all()}
    for i, row in enumerate(rows['topics']):
        topic = existing.pop(row['id'], None) or MeetingTopic(meeting=meeting)
        topic.order, topic.title, topic.dept = i, row['title'], row['dept']
        topic.save()
    for topic in existing.values():
        topic.delete()

    if rows['followups'] is not None:
        meeting.followups.all().delete()
        MeetingFollowup.objects.bulk_create([MeetingFollowup(meeting=meeting, order=i, **row) for i, row in enumerate(rows['followups'])])

    meeting.guests.all().delete()
    MeetingGuest.objects.bulk_create([MeetingGuest(meeting=meeting, order=i, **guest) for i, guest in enumerate(rows['guests'])])


def form_rows(meeting):
    """작성 화면에 깔아 줄 칸 내용. 칸이 생기기 전에 적은 안건 글은 한 줄씩 안건으로 옮겨 보여 준다."""
    if not meeting:
        return {'topics': [], 'followups': [], 'guests': []}
    guests = [{'company': g.company, 'name': g.name, 'title': g.title} for g in meeting.guests.all()] if meeting.pk else []
    if not guests and (meeting.other_attendees or '').strip():      # 명단 칸이 생기기 전에 글로 적은 것은 이름 칸으로 옮겨 보여 준다
        guests = [{'company': '', 'name': piece.strip()[:40], 'title': ''} for piece in meeting.other_attendees.split(',') if piece.strip()]
    topics = [{'id': t.pk, 'title': t.title, 'dept': t.dept, 'source': t.get_source_display()} for t in meeting.topics.all()] if meeting.pk else []
    if not topics and (meeting.agenda or '').strip():
        topics = [{'id': None, 'title': line.strip()[:200], 'dept': '', 'source': ''} for line in meeting.agenda.splitlines() if line.strip()]
    return {'topics': topics, 'guests': guests,
            'followups': [{'title': f.title, 'dept': f.dept} for f in meeting.followups.all()] if meeting.pk else []}


def view_rows(meeting):
    """보기·인쇄 화면용."""
    return {'topics': list(meeting.topics.all()), 'followups': list(meeting.followups.all()),
            'guests': [guest_label(guest) for guest in meeting.guests.all()]}
