# -*- coding: utf-8 -*-
"""搜索结果必须按身份精确选择，禁止抖音号搜索盲点首行。"""
import pytest

import buyin_worker as bw


def row(nick, text='', ident=None):
    return {'nick': nick, 'row_text': text or f'{nick}\n粉丝 1.2万',
            'fans': 12000, 'row': ident or nick}


def test_douyin_id_selects_exact_row_not_blind_first():
    rows = [row('错误首行', '错误首行\n抖音号 other\n粉丝 1万'),
            row('目标新昵称', '目标新昵称\n抖音号 target_123\n粉丝 2万')]
    index, selected, reason = bw._select_result_row(rows, '原昵称', 'target_123')
    assert index == 1
    assert selected['nick'] == '目标新昵称'
    assert reason == '抖音号精确匹配'


def test_douyin_id_without_id_text_requires_exact_nickname():
    rows = [row('近似昵称'), row('目标昵称')]
    index, selected, reason = bw._select_result_row(rows, '目标昵称', 'target_123')
    assert index == 1
    assert selected['nick'] == '目标昵称'
    assert reason == '昵称精确匹配'


def test_nickname_search_rejects_close_name_even_with_fans():
    with pytest.raises(bw.SearchNoMatch, match='昵称可能有误或号已注销'):
        bw._select_result_row([row('梦慈麻麻')], '梦慈妈妈', '')


def test_short_douyin_id_does_not_substring_match_longer_id():
    with pytest.raises(bw.SearchNoMatch):
        bw._select_result_row(
            [row('别人', '别人\n抖音号 xtarget_1239\n粉丝 1万')],
            '目标', 'target_123')


def test_no_result_never_retries(monkeypatch):
    calls = []
    monkeypatch.setattr(bw, '_search_and_open_once', lambda *args: calls.append(args) or (_ for _ in ()).throw(bw.SearchNoMatch('0结果')))
    with pytest.raises(bw.SearchNoMatch):
        bw._search_and_open(object(), '目标', '', 'cid')
    assert len(calls) == 1


def test_identity_mismatch_retries_at_most_twice(monkeypatch):
    calls = []
    monkeypatch.setattr(bw, '_human_sleep', lambda *args: None)

    def mismatch(*args):
        calls.append(args)
        raise bw.ProfileIdentityMismatch('串号')

    monkeypatch.setattr(bw, '_search_and_open_once', mismatch)
    with pytest.raises(bw.ProfileIdentityMismatch):
        bw._search_and_open(object(), '目标', 'target_123', 'cid')
    assert len(calls) == 3


def test_identity_mismatch_can_succeed_on_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(bw, '_human_sleep', lambda *args: None)

    def sometimes(*args):
        calls.append(args)
        if len(calls) == 1:
            raise bw.ProfileIdentityMismatch('第一次串号')
        return 'profile', '目标'

    monkeypatch.setattr(bw, '_search_and_open_once', sometimes)
    assert bw._search_and_open(object(), '目标', '', 'cid') == ('profile', '目标')
    assert len(calls) == 2


def test_profile_read_failure_is_not_identity_pass(monkeypatch):
    class BrokenProfile:
        def is_closed(self):
            return False

        def evaluate(self, script):
            raise ValueError('DOM unavailable')

    monkeypatch.setattr(bw.time, 'sleep', lambda _: None)
    monkeypatch.setattr(bw, '_dump_page', lambda *args: None)
    with pytest.raises(bw.ProfileIdentityMismatch, match='读取异常'):
        bw._verify_profile_identity(BrokenProfile(), '目标', '目标', '', 'cid')


def test_exact_id_cannot_make_wrong_selected_nickname_pass(monkeypatch):
    class WrongProfile:
        def is_closed(self):
            return False

        def evaluate(self, script):
            return '红警直播阿文\n' + ('x' * 1600)

    monkeypatch.setattr(bw, '_dump_page', lambda *args: None)
    with pytest.raises(bw.ProfileIdentityMismatch, match='不是目标达人'):
        bw._verify_profile_identity(WrongProfile(), '嘉嘉嘉曼（生活版）', '红警直播阿文', 'awen3339', 'cid')


def test_target_nickname_passes_after_normalization():
    class CorrectProfile:
        def is_closed(self):
            return False

        def evaluate(self, script):
            return ' 嘉嘉嘉曼(生活版) \n其他资料'

    bw._verify_profile_identity(CorrectProfile(), '嘉嘉嘉曼（生活版）', '列表昵称', 'target_id', 'cid')
