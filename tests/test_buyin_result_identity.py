# -*- coding: utf-8 -*-
"""搜索只负责找人；主页平台 aweme_id/可见抖音号才负责证明身份。"""
import pytest

import buyin_worker as bw


@pytest.fixture(autouse=True)
def fast_no_disk(monkeypatch):
    monkeypatch.setattr(bw.time, 'sleep', lambda _: None)
    monkeypatch.setattr(bw, '_dump_page', lambda *args: None)


def row(nick, text='', ident=None):
    return {'nick': nick, 'row_text': text or f'{nick}\n粉丝 1.2万',
            'fans': 12000, 'row': ident or nick}


def profile(text):
    class FakeProfile:
        url = 'https://buyin.jinritemai.com/dashboard/daren-profile?author_id=123'

        def is_closed(self):
            return False

        def evaluate(self, script):
            return text
    return FakeProfile()


def xhr(nick, douyin_id, url='https://buyin.jinritemai.com/pc/author/detail'):
    return [{'url': url, 'body': {'data': {'author_base': {
        'nickname': nick, 'aweme_id': douyin_id,
    }}}}]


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
        identity = {'status': 'matched', 'actual_name': '目标', 'actual_douyin_id': ''}
        return 'profile', '目标', identity

    monkeypatch.setattr(bw, '_search_and_open_once', sometimes)
    assert bw._search_and_open(object(), '目标', '', 'cid') == (
        'profile', '目标', {'status': 'matched', 'actual_name': '目标', 'actual_douyin_id': ''})
    assert len(calls) == 2


def test_profile_read_failure_is_not_identity_pass():
    class BrokenProfile:
        def is_closed(self):
            return False

        def evaluate(self, script):
            raise ValueError('DOM unavailable')

    with pytest.raises(bw.ProfileIdentityMismatch, match='读取异常'):
        bw._verify_profile_identity(BrokenProfile(), '目标', '目标', '', 'cid')


def test_same_verified_profile_id_allows_rename():
    result = bw._verify_profile_identity(
        profile('红警直播阿文\n粉丝 1.2万'), '嘉嘉嘉曼（生活版）', '红警直播阿文',
        'awen3339', 'cid', xhr_bucket=xhr('红警直播阿文', 'awen3339'))
    assert result['status'] == 'renamed'
    assert result['actual_name'] == '红警直播阿文'
    assert result['actual_douyin_id'] == 'awen3339'
    assert result['id_source'] == 'profile_xhr_aweme_id'


def test_search_card_id_alone_does_not_prove_profile_identity():
    with pytest.raises(bw.ProfileIdentityMismatch, match='主页身份未核验'):
        bw._verify_profile_identity(
            profile('红警直播阿文\n粉丝 1.2万'), '嘉嘉嘉曼（生活版）', '红警直播阿文',
            'awen3339', 'cid', xhr_bucket=[])


def test_url_and_request_backfill_do_not_prove_profile_identity():
    page = profile('红警直播阿文\n粉丝 1.2万')
    page.url += '&aweme_id=awen3339&douyin_id=awen3339'
    with pytest.raises(bw.ProfileIdentityMismatch, match='禁止用 URL'):
        bw._verify_profile_identity(
            page, '嘉嘉嘉曼（生活版）', '红警直播阿文', 'awen3339', 'cid', xhr_bucket=[])


def test_different_verified_profile_id_rejects():
    with pytest.raises(bw.ProfileIdentityMismatch, match='不是目标达人'):
        bw._verify_profile_identity(
            profile('红警直播阿文\n粉丝 1.2万'), '嘉嘉嘉曼（生活版）', '红警直播阿文',
            'awen3339', 'cid', xhr_bucket=xhr('红警直播阿文', 'someone_else'))


def test_visible_profile_id_can_verify_rename():
    result = bw._verify_profile_identity(
        profile('红警直播阿文\n抖音号：awen3339\n粉丝 1.2万'),
        '嘉嘉嘉曼（生活版）', '红警直播阿文', 'awen3339', 'cid', xhr_bucket=[])
    assert result['status'] == 'renamed'
    assert result['id_source'] == 'profile_visible_douyin_id'


def test_conflicting_visible_and_xhr_ids_reject():
    with pytest.raises(bw.ProfileIdentityMismatch, match='身份证据冲突'):
        bw._verify_profile_identity(
            profile('红警直播阿文\n抖音号：another_id'), '嘉嘉嘉曼（生活版）', '红警直播阿文',
            'awen3339', 'cid', xhr_bucket=xhr('红警直播阿文', 'awen3339'))


def test_xhr_nickname_must_match_profile_visible_nickname():
    with pytest.raises(bw.ProfileIdentityMismatch, match='主页身份未核验'):
        bw._verify_profile_identity(
            profile('红警直播阿文\n粉丝 1.2万'), '嘉嘉嘉曼（生活版）', '红警直播阿文',
            'awen3339', 'cid', xhr_bucket=xhr('别的作者', 'awen3339'))


def test_target_nickname_passes_after_normalization():
    result = bw._verify_profile_identity(
        profile(' 嘉嘉嘉曼(生活版) \n其他资料'), '嘉嘉嘉曼（生活版）', '列表昵称',
        'target_id', 'cid', xhr_bucket=xhr('嘉嘉嘉曼(生活版)', 'target_id'))
    assert result['status'] == 'matched'
    assert result['actual_douyin_id'] == 'target_id'


def test_no_id_keeps_strict_nickname_path():
    result = bw._verify_profile_identity(
        profile('目标昵称\n其他资料'), '目标昵称', '列表昵称', '', 'cid', xhr_bucket=[])
    assert result['status'] == 'matched'
    assert result['actual_name'] == '目标昵称'
    assert result['actual_douyin_id'] == ''


def test_no_id_cannot_assume_rename():
    with pytest.raises(bw.ProfileIdentityMismatch, match='主页昵称不一致'):
        bw._verify_profile_identity(
            profile('新昵称\n其他资料'), '旧昵称', '新昵称', '', 'cid', xhr_bucket=[])


def test_profile_xhr_parser_ignores_url_and_request_shaped_strings():
    entries = [{'url': 'https://example.test/detail?aweme_id=fake',
                'body': '{"nickname":"目标","aweme_id":"fake"}'}]
    assert bw._profile_xhr_identities(entries) == []


def test_platform_search_xhr_can_select_renamed_row_only_for_navigation():
    rows = [row('别的账号'), row('DAP女鞋姐妹团')]
    index, selected, reason = bw._select_result_row(
        rows, '搭配师W', 'dapeishi_w',
        search_xhr=xhr('DAP女鞋姐妹团', 'dapeishi_w',
                       'https://buyin.jinritemai.com/pc/search_feed_author'))
    assert index == 1
    assert selected['nick'] == 'DAP女鞋姐妹团'
    assert '仅供选行' in reason


def test_platform_search_xhr_with_other_id_cannot_select_renamed_row():
    with pytest.raises(bw.SearchNoMatch):
        bw._select_result_row(
            [row('DAP女鞋姐妹团')], '搭配师W', 'dapeishi_w',
            search_xhr=xhr('DAP女鞋姐妹团', 'another_account'))


def account_xhr(nick, douyin_id,
                url='https://buyin.jinritemai.com/square_pc_api/homePage/author/profile?uid=real'):
    return [{'url': url, 'body': {'code': 0, 'data': {
        'nickname': nick, 'account_douyin': douyin_id,
    }}}]


def test_homepage_account_douyin_verifies_profile_identity():
    result = bw._verify_profile_identity(
        profile('DAP女鞋姐妹团\n粉丝 1125'), 'DAP女鞋姐妹团', 'DAP女鞋姐妹团',
        '73538469694', 'cid', xhr_bucket=account_xhr('DAP女鞋姐妹团', '73538469694'))
    assert result['status'] == 'matched'
    assert result['actual_douyin_id'] == '73538469694'
    assert result['id_source'] == 'profile_xhr_account_douyin'
    assert '/homePage/author/profile' in result['evidence_urls'][0]


def test_account_douyin_outside_homepage_profile_is_not_identity_evidence():
    entries = account_xhr(
        'DAP女鞋姐妹团', '73538469694',
        'https://buyin.jinritemai.com/square_pc_api/square/search_feed_author')
    assert bw._profile_xhr_identities(entries) == []
    with pytest.raises(bw.ProfileIdentityMismatch, match='主页身份未核验'):
        bw._verify_profile_identity(
            profile('DAP女鞋姐妹团\n粉丝 1125'), 'DAP女鞋姐妹团', 'DAP女鞋姐妹团',
            '73538469694', 'cid', xhr_bucket=entries)


def test_homepage_account_douyin_mismatch_still_rejects():
    with pytest.raises(bw.ProfileIdentityMismatch, match='不是目标达人'):
        bw._verify_profile_identity(
            profile('DAP女鞋姐妹团\n粉丝 1125'), '搭配师W', 'DAP女鞋姐妹团',
            'dapeishi_w', 'cid', xhr_bucket=account_xhr('DAP女鞋姐妹团', '73538469694'))
