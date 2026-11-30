"""Synthetic offline interpretation and transport/constructor equivalence."""

import base64
import hashlib
import hmac
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad

from pycomcigan import TimeTable
from pycomcigan.service_protocol import parse_service_protocol
from pycomcigan.timetable import Lecture, TimeTableData
from scripts.check_live_parser import validate_timetable
from test_encoded_fields import FIXTURES, PAGE as ENCODED_PAGE
from test_post_page_transport import POST_PAGE
from test_service_protocol import KEY
from test_timetable import BASE_PAGE


SCHOOL = (5000, 'region', 'synthetic school', 123)
LEGACY_PAGE = BASE_PAGE.format(
    teacher_expression="성명=자료.자료446[th];",
    subject_expression="과목명=자료.자료492[sb];",
)
MODERN_PAGE = (POST_PAGE.replace('자료119', 'xTeacher')
               .replace('자료123', 'xSubject')
               .replace('자료108', 'xUpdate')
               .replace('자료158', 'xCurrent')
               .replace('자료167', 'xOriginal'))


def envelope(data, key):
    """Encrypt synthetic samples; fixed-vector authentication tests remain separate."""
    iv = bytes(range(16, 32))
    ciphertext = AES.new(key, AES.MODE_CBC, iv).encrypt(pad(data, 16))
    head = ':'.join(('enc5', base64.b64encode(iv).decode('ascii'),
                     base64.b64encode(ciphertext).decode('ascii')))
    tag = hmac.new(hashlib.sha256(key).digest(), head.encode('ascii'), hashlib.sha256).digest()
    return head + ':' + base64.b64encode(tag).decode('ascii')


def sample(codes, marked):
    # The modern variant changes table indices as well as field names and
    # transport. Both layouts must produce the same semantic timetable.
    original, current = (1002002, 1001001) if marked else (1001, 2002)
    teachers = ['', 'teacher B*', 'teacher A*'] if marked else ['', 'teacher A*', 'teacher B*']
    subjects = ['', 'subject B', 'subject A'] if marked else ['', 'subject A', 'subject B']
    return {
        '지역명': 'region', '학년도': 2026, '시작일': '2026-11-09',
        '일과시간': ['09:00'], '담임': [[2 if marked else 1, 0]],
        codes[2]: teachers,
        codes[3]: subjects,
        codes[4]: '2026-11-09 12:00',
        codes[5]: [[], [[], [2, [3, f'>{current}' if marked else current, current, 0], [0]]]],
        codes[6]: [[], [[], [2, [3, original, current, 0], [0]]]],
        '분리': 1000 if marked else 100,
        '변경알림': '1' if marked else '0',
    }


def snapshot(table):
    def period(lesson):
        assert isinstance(lesson, TimeTableData)
        original = lesson.original
        if original is not None:
            assert isinstance(original, Lecture)
        return (lesson.period, lesson.subject, lesson.teacher, lesson.replaced,
                None if original is None else (original.period, original.subject, original.teacher))
    return {
        'metadata': (table.school_code, table.local_code, table.school_name,
                     table.local_name, table.school_year, table.start_date,
                     table.update_date, table.day_time, table.homeroom(1, 1)),
        'grid': [[[list(map(period, day)) for day in classroom]
                  for classroom in grade] for grade in table.timetable],
    }


@pytest.mark.parametrize('page,marked', [(LEGACY_PAGE, False), (MODERN_PAGE, True)],
                         ids=['legacy-get', 'modern-post'])
def test_offline_response_matches_public_constructor_and_expected_models(page, marked):
    protocol = parse_service_protocol(page)
    codes = TimeTable._get_comcigan_codes(page)
    data = sample(codes, marked)
    payload = json.dumps(data)
    if marked:
        payload = envelope(payload.encode(), key=KEY)

    with patch('pycomcigan.timetable.get_comcigan_response_for_codes') as service, \
         patch('pycomcigan.timetable.school_search') as search, \
         patch('pycomcigan.timetable.get_response_encoding') as request, \
         patch('pycomcigan.helpers.urlopen') as urlopen:
        offline = TimeTable._from_response(payload, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes, protocol)
        service.assert_not_called()
        search.assert_not_called()
        request.assert_not_called()
        urlopen.assert_not_called()

    with patch('pycomcigan.timetable.get_comcigan_response_for_codes',
               return_value=SimpleNamespace(text=page)), \
         patch('pycomcigan.timetable.school_search', return_value=[SCHOOL]), \
         patch('pycomcigan.timetable.get_response_encoding',
               return_value=SimpleNamespace(text=payload)):
        public = TimeTable(SCHOOL[2], school_code=SCHOOL[3])

    actual = snapshot(offline)
    assert actual == snapshot(public)
    assert actual['metadata'] == (123, 5000, 'synthetic school', 'region', 2026,
                                  '2026-11-09', '2026-11-09 12:00', ['09:00'], 'teacher A')
    assert actual['grid'][0] == []
    assert actual['grid'][1][0] == []
    assert actual['grid'][1][1][0] == []
    first, second = actual['grid'][1][1][1:]
    assert first[:3] == [
        (1, 'subject B', 'teacher B', True, (1, 'subject A', 'teacher A')),
        (2, 'subject B', 'teacher B', False, None),
        (3, '', '', False, None),
    ]
    assert first[3:] == [(p, '', '', False, None) for p in range(4, 9)]
    assert second == [(p, '', '', False, None) for p in range(1, 9)]
    assert validate_timetable(data, SCHOOL, codes) == 'start=2026-11-09, classes=1, subjects=2'


@pytest.mark.parametrize('failure,exception', [
    ('missing', KeyError), ('truncated', ValueError), ('mismatch', ValueError),
])
def test_missing_original_information_is_not_an_empty_lesson(failure, exception):
    protocol = parse_service_protocol(LEGACY_PAGE)
    codes = TimeTable._get_comcigan_codes(LEGACY_PAGE)
    data = sample(codes, False)
    if failure == 'missing':
        del data[codes[6]]
    elif failure == 'truncated':
        data[codes[6]][1][1][1] = [3, 1001]
    else:
        data[codes[6]][1][1] = [1, [0]]
    with pytest.raises(exception):
        TimeTable._from_response(json.dumps(data), SCHOOL[0], SCHOOL[2], SCHOOL[3], codes, protocol)
    with pytest.raises(exception):
        validate_timetable(data, SCHOOL, codes)


def test_encoded_fields_fixture_is_replayable_and_matches_public_path():
    protocol = parse_service_protocol(ENCODED_PAGE)
    codes = TimeTable._get_comcigan_codes(ENCODED_PAGE)
    payload = FIXTURES['timetable']
    with patch('pycomcigan.helpers.urlopen') as network:
        offline = TimeTable._from_response(payload, 5000, '테스트고', 123, codes, protocol)
        network.assert_not_called()
    with patch('pycomcigan.timetable.get_comcigan_response_for_codes',
               return_value=SimpleNamespace(text=ENCODED_PAGE)), \
         patch('pycomcigan.timetable.school_search', return_value=[[5000, '지역', '테스트고', 123]]), \
         patch('pycomcigan.timetable.get_response_encoding',
               return_value=SimpleNamespace(text=payload)):
        public = TimeTable('테스트고', school_code=123)
    assert snapshot(offline) == snapshot(public)
    assert offline.start_date == '2026-11-09'
    assert offline.update_date == '2026-11-11 12:34:56'
    assert offline.day_time == ['09:00']
    assert offline.homeroom(1, 1) == '교사'
    assert offline.timetable[1][1][1][0].subject == '수학'


def test_offline_authentication_failure_does_not_construct_models():
    protocol = parse_service_protocol(MODERN_PAGE)
    codes = TimeTable._get_comcigan_codes(MODERN_PAGE)
    payload = envelope(json.dumps(sample(codes, True)).encode(), key=KEY)
    body, tag = payload.rsplit(':', 1)
    tampered = body + ':' + ('A' if tag[0] != 'A' else 'B') + tag[1:]
    with patch('pycomcigan.timetable._parse_timetable_data') as parse, \
         patch('pycomcigan.helpers.urlopen') as network, \
         pytest.raises(RuntimeError, match='authentication failed'):
        TimeTable._from_response(tampered, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes, protocol)
    parse.assert_not_called()
    network.assert_not_called()


def test_decoded_data_replay_does_not_mutate_input_or_share_lesson_objects():
    codes = TimeTable._get_comcigan_codes(LEGACY_PAGE)
    data = sample(codes, False)
    before = deepcopy(data)
    first = TimeTable._from_data(data, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes)
    second = TimeTable._from_data(data, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes)
    assert data == before
    assert snapshot(first) == snapshot(second)
    first.timetable[1][1][1][0].original.subject = 'edited'
    first.day_time.append('10:00')
    assert second.timetable[1][1][1][0].original.subject == 'subject A'
    assert second.day_time == ['09:00']
    assert data == before


@pytest.mark.parametrize('field_index', [5, 6], ids=['current', 'original'])
@pytest.mark.parametrize('value,detail', [
    *((value, 'code') for value in ['invalid', '>invalid', -1, '-1', True, 1.5, [], {}]),
    (99001, 'subject index'),
    (1999, 'teacher index'),
])
def test_corrupt_period_codes_fail_in_public_replay_and_health_paths(field_index, value, detail):
    protocol = parse_service_protocol(LEGACY_PAGE)
    codes = TimeTable._get_comcigan_codes(LEGACY_PAGE)
    data = sample(codes, False)
    data[codes[field_index]][1][1][1][1] = value
    payload = json.dumps(data)
    match = f'invalid timetable period {detail}'
    with pytest.raises(ValueError, match=match):
        TimeTable._from_response(payload, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes, protocol)
    with pytest.raises(ValueError, match=match):
        validate_timetable(data, SCHOOL, codes)
    with patch('pycomcigan.timetable.get_comcigan_response_for_codes',
               return_value=SimpleNamespace(text=LEGACY_PAGE)), \
         patch('pycomcigan.timetable.school_search', return_value=[SCHOOL]), \
         patch('pycomcigan.timetable.get_response_encoding',
               return_value=SimpleNamespace(text=payload)), \
         pytest.raises(ValueError, match=match):
        TimeTable(SCHOOL[2], school_code=SCHOOL[3])


@pytest.mark.parametrize('value', [None, '', 0, '0', '>0'])
def test_legacy_empty_period_sentinels_are_preserved(value):
    codes = TimeTable._get_comcigan_codes(LEGACY_PAGE)
    data = sample(codes, False)
    for field in codes[5:7]:
        data[field][1][1][1][3] = value
    table = TimeTable._from_data(data, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes)
    lesson = table.timetable[1][1][1][2]
    assert (lesson.period, lesson.subject, lesson.teacher, lesson.replaced, lesson.original) == (
        3, '', '', False, None
    )


@pytest.mark.parametrize('only_empty', [False, True], ids=['mixed', 'all-empty'])
def test_explicit_zero_day_class_preserves_public_indexing(only_empty):
    codes = TimeTable._get_comcigan_codes(LEGACY_PAGE)
    data = sample(codes, False)
    for field in codes[5:7]:
        if only_empty:
            data[field][1][1] = [0]
        else:
            data[field][1].insert(1, [0])

    with patch('pycomcigan.timetable.get_comcigan_response_for_codes',
               return_value=SimpleNamespace(text=LEGACY_PAGE)), \
         patch('pycomcigan.timetable.school_search', return_value=[SCHOOL]), \
         patch('pycomcigan.timetable.get_response_encoding',
               return_value=SimpleNamespace(text=json.dumps(data))):
        table = TimeTable(SCHOOL[2], school_code=SCHOOL[3])

    assert table.timetable[1][1] == [[]]
    if only_empty:
        with pytest.raises(ValueError, match='empty timetable structure'):
            validate_timetable(data, SCHOOL, codes)
    else:
        assert table.timetable[1][2][1][0].subject == 'subject B'
        assert 'classes=2' in validate_timetable(data, SCHOOL, codes)

    data[codes[6]][1][1] = [1, [0]]
    with pytest.raises(ValueError, match='inconsistent timetable class or day structure'):
        validate_timetable(data, SCHOOL, codes)


@pytest.mark.parametrize('current,original,expected', [
    ([0], [1, 1001], ('', '', True, 'subject A')),
    ([1, 2002], [0], ('subject B', 'teacher B', True, None)),
    ([1, 2002], [2, 2002, 0], ('subject B', 'teacher B', False, None)),
], ids=['cancelled', 'added', 'different-period-counts'])
def test_counted_short_days_preserve_existing_empty_and_changed_lessons(current, original, expected):
    codes = TimeTable._get_comcigan_codes(LEGACY_PAGE)
    data = sample(codes, False)
    data[codes[5]][1][1][1] = current
    data[codes[6]][1][1][1] = original
    table = TimeTable._from_data(data, SCHOOL[0], SCHOOL[2], SCHOOL[3], codes)
    day = table.timetable[1][1][1]
    assert len(day) == 8
    lesson = day[0]
    assert (lesson.subject, lesson.teacher, lesson.replaced,
            lesson.original.subject if lesson.original else None) == expected
    assert all(p.subject == '' and p.original is None and not p.replaced for p in day[1:])
    assert 'classes=1' in validate_timetable(data, SCHOOL, codes)
