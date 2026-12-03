"""Automatic calendar offers must not duplicate service recommendations or bookings."""
import json
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import SecretStr

from catix import personal_calendar
from catix.agent import events
from catix.api import ask
from catix.api.app import app
from catix.common.citations import AnswerSource
from catix.innohassle import token
from catix.settings import settings
from tests.test_api import FakeChats


@pytest.fixture
def extraction(monkeypatch):
    day = (datetime.now(settings.tz) + timedelta(days=1)).date()
    calls, proposals = [], []
    result = events.Events(events=[events.Event(title='Football', day=day, start_time=time(18, 30), end_time=time(20, 30), room=None, source=None)])

    class Model:
        def invoke(self, prompt, **kwargs):
            calls.append(prompt)
            return result

    monkeypatch.setattr(events, '_model', Model)
    monkeypatch.setattr(personal_calendar, 'propose', lambda items, chat_id=None: proposals.extend(items) or [
        (f'p{i}', item) for i, item in enumerate(items)])
    return day, result, calls, proposals


def service_turn(day, name='sport_get_sport_trainings', data=None):
    training = {'training_id': 49071, 'name': 'Football', 'starts_at': f'{day}T18:30:00+03:00',
                'ends_at': f'{day}T20:30:00+03:00', 'place': 'Stadium', 'can_check_in': True, 'checked_in': False}
    call = {'id': 'read', 'name': 'call_api_tool', 'args': {'name': name, 'arguments': {}}}
    return [HumanMessage('на какие я могу записаться занятия на завтра (спорт)?'),
            AIMessage('', tool_calls=[call]),
            ToolMessage(json.dumps(data or {'range': [str(day), str(day)], 'trainings': [training]}),
                        name=call['name'], tool_call_id='read'),
            AIMessage('Завтра Football — 18:30–20:30, стадион.')]


@pytest.fixture
def http_answer(monkeypatch):
    kept = FakeChats()
    monkeypatch.setattr(ask, 'chats', kept)
    monkeypatch.setattr(ask.attachments, 'list_for_chat', lambda *args: [])
    monkeypatch.setattr(ask.groups, 'website_chat_ids', lambda *a: set())
    monkeypatch.setattr(ask.groups, 'website_groups', lambda *a: [])
    monkeypatch.setattr(ask.titles, 'name', lambda *args: None)
    monkeypatch.setattr(token, 'claims', lambda value: {'uid': 'calendar-test', 'email': 'test@innopolis.university'})

    def run(messages, *, streamed=False, sources=None):
        class Graph:
            def __init__(self):
                self.checkpointer = self

            async def aget_state(self, config):
                return SimpleNamespace(values={'sources': {}}, config={'configurable': {'checkpoint_id': 'cp'}}, interrupts=[])

            async def adelete_thread(self, thread_id):
                pass

            async def ainvoke(self, *args, **kwargs):
                return {'messages': messages, 'sources': sources or {}}

            async def astream(self, *args, **kwargs):
                yield 'values', await self.ainvoke()

        monkeypatch.setattr(ask, 'agent', Graph)
        response = TestClient(app).post('/ask/stream' if streamed else '/ask/',
                                        json={'query': messages[0].text}, headers={'Authorization': 'Bearer synthetic'})
        assert response.status_code == 200, response.text
        if streamed:
            blocks = response.text.split('\n\n')
            body = next(json.loads(block.split('data: ', 1)[1]) for block in blocks if block.startswith('event: done\n'))
        else:
            body = response.json()
        assert kept.answers[-1]['response'].model_dump(mode='json')['calendar_events'] == body['calendar_events']
        return body

    return run


@pytest.mark.parametrize('streamed', [False, True])
def test_sport_recommendations_do_not_start_calendar_extraction(http_answer, extraction, streamed):
    day, _, calls, proposals = extraction
    response = http_answer(service_turn(day), streamed=streamed)
    assert response['calendar_events'] == []
    assert [offer['title'] for offer in response['signup_offers']] == ['Football']
    assert calls == [], 'A service-only answer must not spend another model call extracting the same events'
    assert proposals == []


@pytest.mark.parametrize('name', ['account_get_my_schedule', 'rooms_book_room'])
def test_schedule_and_booking_answers_do_not_offer_duplicates(http_answer, extraction, name):
    day, _, calls, proposals = extraction
    response = http_answer(service_turn(day, name))
    assert response['calendar_events'] == []
    assert calls == proposals == []


def moodle_turn(day, what='deadlines', shared=False):
    item = {'kind': 'quiz', 'course': 'English', 'shared': shared, 'name': 'Football', 'due': f'{day:%Y-%m-%d %a} 18:30',
            'url': 'https://moodle.innopolis.university/mod/quiz/view.php?id=1'}
    return [HumanMessage('какие у меня дедлайны?'),
            AIMessage('', tool_calls=[{'id': 'moodle', 'name': 'get_my_moodle', 'args': {'what': what}}]),
            ToolMessage(json.dumps({'what': what, 'items': [item], 'total': 1, 'truncated': False}),
                        name='get_my_moodle', tool_call_id='moodle'),
            AIMessage('Завтра в 18:30 дедлайн Football.')]


def test_own_moodle_deadlines_do_not_start_calendar_extraction(http_answer, extraction):
    day, _, calls, proposals = extraction
    response = http_answer(moodle_turn(day))
    assert response['calendar_events'] == []
    assert calls == proposals == []


def test_moodle_grades_do_not_suppress_calendar_offers(extraction):
    day = extraction[0]
    assert events.origins(moodle_turn(day, what='grades')) == {}


def test_agenda_shared_moodle_deadline_is_addable_own_is_not(extraction):
    day = extraction[0]
    rows = [{'source': 'moodle', 'shared': shared, 'title': title, 'date': f'{day:%Y-%m-%d %a}', 'time': '18:30',
             'starts_at': f'{day}T18:30:00+03:00'} for shared, title in ((True, 'Shared quiz'), (False, 'Own quiz'))]
    messages = [HumanMessage('мои дедлайны'),
                AIMessage('', tool_calls=[{'id': 'agenda', 'name': 'call_api_tool', 'args': {
                    'name': 'account_get_my_schedule', 'arguments': {'services': ['moodle']}}}]),
                ToolMessage(json.dumps({'events': rows}), name='call_api_tool', tool_call_id='agenda')]
    context = events.origins(messages)
    assert [item['names'] for item in context['independent']] == [['Shared quiz']]
    assert [item['names'] for item in context['excluded']] == [['Own quiz']]


@pytest.mark.parametrize('enrollment', ['internal'])
def test_events_with_internal_signup_only_skip_calendar_extraction(http_answer, extraction, enrollment):
    day, _, calls, proposals = extraction
    item: dict = {'id': 'a' * 24, 'title': 'Football', 'starts_at': f'{day}T18:30:00+03:00',
            'ends_at': f'{day}T20:30:00+03:00'}
    if enrollment:
        item['enrollment_info'] = {'type': enrollment, 'capacity': None, 'enrolled_count': 0,
                                   'url': 'https://example.org/register' if enrollment == 'external' else None}
    response = http_answer(service_turn(day, 'events_get_event', {'event': item}))
    assert bool(response['calendar_events']) is (enrollment != 'internal')
    assert bool(calls) is (enrollment != 'internal')
    assert bool(proposals) is (enrollment != 'internal')


def with_deadline(messages):
    """A service recommendation and a retrieved deadline in the same answer/paragraph."""
    report = '{"results": [{"ref": "m0", "text": "Дедлайн по математике завтра в 18:30"}]}'
    messages[-1:] = [AIMessage('', tool_calls=[{'id': 'docs', 'name': 'search', 'args': {'queries': ['дедлайн']}}]),
                    ToolMessage(report, name='search', tool_call_id='docs'),
                    AIMessage('Завтра Football — 18:30–20:30; дедлайн по математике в 18:30 [m0].')]
    return {'m0': {'wiki': True, 'key': 'wiki:1', 'title': 'Дедлайны', 'link': 'https://example.org/deadlines'}}


@pytest.mark.parametrize('streamed', [True])
def test_mixed_answer_keeps_deadline_not_service_event_even_with_wrong_citation(http_answer, extraction, streamed):
    day, result, calls, proposals = extraction
    messages = service_turn(day)
    sources = with_deadline(messages)
    result.events[0].source = 1  # Even a model misattribution must not reoffer the known service event.
    result.events.extend([
        events.Event(title='Дедлайн по математике', day=day, start_time=time(18, 30), end_time=None, room=None, source=1),
        events.Event(title='Выдуманный дедлайн', day=day, start_time=time(19), end_time=None, room=None, source=99),
    ])
    response = http_answer(messages, sources=sources, streamed=streamed)
    assert [item['title'] for item in response['calendar_events']] == ['Дедлайн по математике']
    assert response['calendar_events'][0]['source_url'] == 'https://example.org/deadlines'
    assert len(calls) == 1 and len(proposals) == 1


def test_real_graph_preserves_calendar_origin(monkeypatch, extraction):
    from catix.agent import core
    from catix.innohassle import mcp_client
    from catix.agent.tools import AgentContext
    from tests.test_roles import ScriptedModel

    day, _, calls, _ = extraction
    agenda = {'range': [str(day), str(day)], 'events': [
        {'title': 'Football', 'starts_at': f'{day}T18:30:00+03:00', 'ends_at': f'{day}T20:30:00+03:00'}],
        'total': 1, 'sources': {}, 'complete': True, 'not_read': [], 'truncated': False}

    async def request(method, payload, token=None, **credentials):
        return agenda

    monkeypatch.setattr(mcp_client, 'request', request)
    monkeypatch.setattr(mcp_client, 'request_sync', lambda *args, **kwargs: agenda)
    monkeypatch.setattr(core.store, 'visible_chats', lambda *args: [])
    model = ScriptedModel(responses=[
        AIMessage('', tool_calls=[{'name': 'call_api_tool', 'id': 'agenda', 'args': {
            'name': 'account_get_my_schedule', 'arguments': {'date_from': str(day), 'date_to': str(day)}}}]),
        AIMessage('Завтра Football в 18:30.'),
    ])
    result = core.build_agent(model, guardrail=False).invoke({'messages': [HumanMessage('Что у меня завтра?')]},
                {'configurable': {'thread_id': 'calendar-origins'}},
                context=AgentContext(innohassle_token=SecretStr('synthetic-user'), innohassle_id='synthetic-owner'))
    assert events.origins(result['messages']).get('service') is True
    assert events.extract(core.final_answer(result['messages'], {}).answer, origins=events.origins(result['messages'])) == []
    assert calls == []




@pytest.mark.parametrize('mode', ['old', 'discovery'])
def test_noncurrent_or_unrelated_tools_cannot_suppress_calendar_offers(extraction, mode):
    day, _, calls, _ = extraction
    messages = service_turn(day)
    if mode == 'old':
        messages.extend([HumanMessage('Новый вопрос'), AIMessage('Экзамен завтра в 18:30.')])
    elif mode == 'unpaired':
        messages[2].tool_call_id = 'not-the-call'
    elif mode == 'wrong_name':
        messages[2].name = 'get_my_schedule'
    else:
        name = 'search_api_tools' if mode == 'discovery' else 'printers_print_get_printers_status'
        messages = service_turn(day, name)
    assert events.origins(messages) == {}
    assert events.extract(messages[-1].text, origins=events.origins(messages))
    assert len(calls) == 1


@pytest.mark.parametrize('body', ['not json'])
def test_failed_service_results_do_not_become_independent_reminders(extraction, body):
    day, _, calls, _ = extraction
    messages = service_turn(day)
    messages[2].content = body
    assert events.extract(messages[-1].text, origins=events.origins(messages)) == []
    assert calls == []


@pytest.mark.parametrize(('decoration', 'evidence'), [('training', 'same-start')])
def test_decorated_service_event_cannot_borrow_independent_evidence(extraction, decoration, evidence):
    day, result, calls, _ = extraction
    items = [{'title': 'Football', 'starts_at': f'{day}T20:00:00+03:00',
              'enrollment_info': {'type': 'internal'}}]
    if evidence == 'same-start':
        items.append({'title': 'Open robotics lecture', 'starts_at': f'{day}T20:00:00+03:00',
                      'enrollment_info': {'type': 'external'}})
        display, source = 'Robotics talk', None
        answer = 'Tomorrow Football and Open robotics lecture at 20:00.'
    else:
        display, source = 'Homework deadline: Mathematical Analysis', 1
        answer = 'Tomorrow Football at 20:00; Homework deadline: Mathematical Analysis tomorrow at 20:00 [1].'
    messages = service_turn(day, 'events_get_university_events', {'events': items})
    result.events[:] = [
        events.Event(title=f'Football: {decoration}', day=day, start_time=time(20), end_time=None, room=None, source=source),
        events.Event(title=display, day=day, start_time=time(20), end_time=None, room=None, source=source),
    ]
    sources = [AnswerSource(number=1, title='Homework', url='https://example.org/homework', kind='chat')] if source else []
    found = events.extract(answer, sources=sources, origins=events.origins(messages))
    assert [item['title'] for item in found] == [display]
    assert found[0]['source_url'] == ('https://example.org/homework' if source else None)
    assert len(calls) == 1


@pytest.mark.parametrize('enrollment', ['external'])
@pytest.mark.parametrize('mixed', [False, True], ids=['independent-only', 'mixed'])
@pytest.mark.parametrize(('original', 'display', 'original_in_answer'), [
    ('Open lecture on robotics', 'Robotics talk', False),
    ('Open lecture: ' + 'Robotics and autonomous systems research ' * 4, 'Robotics research lecture', True),
], ids=['paraphrased-rewritten-answer', 'over-schema-limit-original-answer'])
def test_independent_event_display_title_is_not_identity(
        extraction, enrollment, mixed, original_in_answer, original, display):
    day, result, calls, _ = extraction
    independent = {'title': original, 'starts_at': f'{day}T20:00:00+03:00'}
    if enrollment:
        independent['enrollment_info'] = {'type': enrollment, 'url': 'https://example.org/register'}
    items = [independent]
    result.events[:] = [events.Event(title=display, day=day, start_time=time(20), end_time=None, room=None, source=None)]
    answer = f'Tomorrow {original if original_in_answer else display} at 20:00.'
    if mixed:
        items.insert(0, {'title': 'Football', 'starts_at': f'{day}T18:30:00+03:00',
                         'enrollment_info': {'type': 'internal'}})
        result.events.insert(0, events.Event(title='Football', day=day, start_time=time(18, 30),
                                             end_time=None, room=None, source=None))
        answer += ' Tomorrow Football at 18:30.'
    messages = service_turn(day, 'events_get_university_events', {'events': items})
    found = events.extract(answer, origins=events.origins(messages))
    assert len(calls) == 1, 'Display-title changes must not block extraction before the model'
    assert [item['title'] for item in found] == [display]
    assert found[0]['starts_at'].endswith('T20:00:00+03:00')
    assert ('Excluded service events (data):' in calls[0]) is mixed


@pytest.mark.parametrize(('day_offset', 'clock'), [(1, time(20))],
                         ids=['wrong-day'])
def test_mixed_independent_timing_does_not_allow_internal_or_unmatched_events(extraction, day_offset, clock):
    day, result, calls, _ = extraction
    messages = service_turn(day, 'events_get_university_events', {'events': [
        {'title': 'Football', 'starts_at': f'{day}T20:00:00+03:00', 'enrollment_info': {'type': 'internal'}},
        {'title': 'Open lecture', 'starts_at': f'{day}T20:00:00+03:00', 'enrollment_info': {'type': 'external'}},
    ]})
    result.events[:] = [
        events.Event(title='Football', day=day, start_time=time(20), end_time=None, room=None, source=None),
        events.Event(title='Public talk', day=day, start_time=time(20), end_time=None, room=None, source=None),
        events.Event(title='Open lecture', day=day + timedelta(days=day_offset), start_time=clock,
                     end_time=None, room=None, source=None),
    ]
    found = events.extract('Tomorrow Football and Public talk at 20:00.', origins=events.origins(messages))
    assert [item['title'] for item in found] == ['Public talk']
    assert len(calls) == 1


@pytest.mark.parametrize(('deadline_time', 'reminder_title'), [
    (None, 'Homework deadline: Mathematical Analysis'),
])
def test_cited_same_subject_reminder_is_independent(extraction, deadline_time, reminder_title):
    day, result, calls, _ = extraction
    messages = service_turn(day, 'account_get_my_schedule', {'events': [
        {'title': 'Mathematical Analysis', 'starts_at': f'{day}T10:00:00+03:00'},
    ]})
    result.events[:] = [
        events.Event(title='Mathematical Analysis', day=day, start_time=time(10), end_time=None, room=None, source=1),
        events.Event(title=reminder_title, day=day,
                     start_time=deadline_time, end_time=None, room=None, source=1),
    ]
    clock = f' at {deadline_time:%H:%M}' if deadline_time else ''
    answer = ('Tomorrow Mathematical Analysis at 10:00; '
              f'{reminder_title} tomorrow{clock} [1].')
    sources = [AnswerSource(number=1, title='Homework', url='https://example.org/homework', kind='chat')]
    found = events.extract(answer, sources=sources, origins=events.origins(messages))
    assert [item['title'] for item in found] == [reminder_title]
    assert found[0]['all_day'] is (deadline_time is None)
    assert found[0]['source_url'] == 'https://example.org/homework'
    assert len(calls) == 1


@pytest.mark.parametrize('marker,sources', [
    ('[1]', []),
    ('', [AnswerSource(number=1, title='Unused', url='https://example.org/unused', kind='chat')]),
])
def test_only_sources_cited_in_answer_allow_independent_calendar_extraction(extraction, marker, sources):
    day, _, calls, _ = extraction
    answer = f'Завтра Football в 18:30. Дедлайн завтра {marker}.'
    assert events.extract(answer, sources=sources, origins=events.origins(service_turn(day))) == []
    assert calls == []
