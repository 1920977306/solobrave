# -*- coding: utf-8 -*-
"""只补空守卫 + 详情采集风控闸（2026-12-07 灰层补采前置）。"""
import pytest

import buyin_worker as bw


def test_fill_empty_body_has_no_overwrite_or_refresh_channel():
    body = bw._collect_put_body({'category': '服饰', 'followers': 120000}, True, False)
    assert body == {
        'category': '服饰', 'followers': 120000,
        '__preserve_raw_existing': True,
    }
    assert '__overwrite_mode' not in body
    assert '__refresh_fields' not in body


def test_default_collect_body_still_overwrites_with_history():
    body = bw._collect_put_body({'category': '服饰'}, False, False)
    assert body['__overwrite_mode'] == 'collect'
    assert body['__refresh_fields'] == bw.COLLECT_REFRESH_FIELDS
    assert '__preserve_raw_existing' not in body


def test_only_empty_mode_survives_worker_restart_via_requester():
    queued = {'requester': bw.COLLECT_REQUESTER_FILL_EMPTY}
    assert bw._collect_only_empty(queued) is True
    body = bw._collect_put_body({'followers': 120000}, bw._collect_only_empty(queued))
    assert body['__preserve_raw_existing'] is True
    assert '__overwrite_mode' not in body
    assert '__refresh_fields' not in body


def test_suspect_marker_is_kept_in_fill_empty_mode():
    body = bw._collect_put_body({'followers': 99}, True, True)
    assert body['__suspect_cache'] is True
    assert body['__preserve_raw_existing'] is True
    assert '__overwrite_mode' not in body


def test_risk_signal_aborts_instead_of_retrying(monkeypatch):
    monkeypatch.setattr(bw, '_square_risk_dom', lambda page: True)
    with pytest.raises(bw.SquareRiskBlocked, match='立即停止'):
        bw._assert_collect_page_safe(object())


@pytest.mark.parametrize('target,actual', [
    ('搭配师W', 'DAP女鞋姐妹团'),
    ('嘉嘉嘉曼（生活版）', '红警直播阿文'),
    ('海贸箱包有限公司', '嘉鹅'),
    ('明赫箱包7', '嘉鹅'),
])
def test_fill_empty_identity_guard_rejects_real_mismatch_shapes(target, actual):
    with pytest.raises(bw.CollectIdentityMismatch, match='已禁止写入'):
        bw._assert_collect_identity(target, actual)


def test_fill_empty_identity_guard_allows_exact_normalized_match():
    assert bw._assert_collect_identity('桑坡月姐鞋靴', '桑坡月姐鞋靴') is None
    assert bw._assert_collect_identity(' 嘉嘉嘉曼（生活版） ', '嘉嘉嘉曼(生活版)') is None


def test_fill_empty_mismatch_stops_before_post_or_put(monkeypatch):
    calls = []
    monkeypatch.setattr(bw, '_job_set', lambda *args, **kwargs: None)
    monkeypatch.setattr(bw, 'collect_pipeline', lambda *args: {
        'tabs_dom': {}, 'xhr_dump': {}, 'shots': [],
    })
    monkeypatch.setattr(bw, 'extract_fields', lambda *args: {
        'name': 'DAP女鞋姐妹团', 'category': '鞋靴箱包',
    })
    monkeypatch.setattr(bw, '_vision_extract_fields', lambda shots: {})
    monkeypatch.setattr(bw, 'summarize_for_notes', lambda fields: '')
    monkeypatch.setattr(bw, 'analyze_talent', lambda fields: ('', '', ''))
    monkeypatch.setattr(bw, 'BROWSER', type('FakeBrowser', (), {'page': None})())

    def fake_api(method, path, *args, **kwargs):
        calls.append((method, path))
        return {'ok': True}

    monkeypatch.setattr(bw, 'api', fake_api)
    bw._run_collect_impl({
        'id': 'identity-guard-test', 'name': '搭配师W',
        'douyin_id': 'dapeishi_w', 'only_empty': True,
    })
    assert calls
    assert all(path != '/api/talents' and not path.startswith('/api/talents/')
               for _method, path in calls)


def verified_identity(status='renamed', actual_id='dapeishi_w', actual_name='DAP女鞋姐妹团'):
    return {
        'status': status, 'actual_name': actual_name,
        'actual_douyin_id': actual_id, 'id_source': 'profile_xhr_aweme_id',
    }


def test_fill_empty_same_verified_id_allows_rename():
    assert bw._assert_collect_identity(
        '搭配师W', 'DAP女鞋姐妹团', 'dapeishi_w', verified_identity()) is None


def test_fill_empty_homepage_account_douyin_allows_rename():
    identity = verified_identity()
    identity['id_source'] = 'profile_xhr_account_douyin'
    assert bw._assert_collect_identity(
        '搭配师W', 'DAP女鞋姐妹团', 'dapeishi_w', identity) is None


def test_fill_empty_different_verified_id_rejects_even_if_search_id_matched():
    with pytest.raises(bw.CollectIdentityMismatch, match='主页抖音号未核验或不一致'):
        bw._assert_collect_identity(
            '搭配师W', 'DAP女鞋姐妹团', 'dapeishi_w',
            verified_identity(actual_id='another_account'))


def test_fill_empty_request_id_without_profile_evidence_rejects():
    with pytest.raises(bw.CollectIdentityMismatch, match='已禁止写入'):
        bw._assert_collect_identity('搭配师W', '搭配师W', 'dapeishi_w', None)


def test_fill_empty_search_card_source_cannot_authorize_rename():
    identity = verified_identity()
    identity['id_source'] = 'search_card'
    with pytest.raises(bw.CollectIdentityMismatch, match='已禁止写入'):
        bw._assert_collect_identity('搭配师W', 'DAP女鞋姐妹团', 'dapeishi_w', identity)


def test_fill_empty_rename_body_has_only_narrow_rename_channel():
    body = bw._collect_put_body(
        {'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w', 'category': '鞋靴箱包'},
        True, False, verified_rename=True)
    assert body['__rename_verified'] is True
    assert body['__preserve_raw_existing'] is True
    assert '__overwrite_mode' not in body
    assert '__refresh_fields' not in body


def test_fill_empty_non_rename_body_has_no_rename_channel():
    body = bw._collect_put_body({'category': '鞋靴箱包'}, True, False, verified_rename=False)
    assert '__rename_verified' not in body


def test_profile_header_followers_override_llm_and_visual_misread(monkeypatch, tmp_path):
    """真实事故形状：页头 3035，LLM/视觉都读成 303；确定性 DOM 真值必须最后覆盖。"""
    calls = []
    monkeypatch.setattr(bw, '_job_set', lambda *args, **kwargs: None)
    monkeypatch.setattr(bw, 'collect_pipeline', lambda *args: {
        'tabs_dom': {'概览': '海乐同鞋靴箱包梅\n3035粉丝江西·南昌'},
        'xhr_dump': {}, 'shots': [],
        'profile_identity': verified_identity(
            status='matched', actual_id='87982709172', actual_name='海乐同鞋靴箱包梅'),
    })
    monkeypatch.setattr(bw, 'extract_fields', lambda *args: {
        'name': '海乐同鞋靴箱包梅', 'douyin_id': '87982709172', 'followers': 303,
    })
    monkeypatch.setattr(bw, '_vision_extract_fields', lambda shots: {'followers': 303})
    monkeypatch.setattr(bw, 'summarize_for_notes', lambda fields: '')
    monkeypatch.setattr(bw, 'analyze_talent', lambda fields: ('', '', ''))
    monkeypatch.setattr(bw, 'BROWSER', type('FakeBrowser', (), {'page': None})())
    monkeypatch.setattr(bw, 'ARCHIVE_DIR', tmp_path)

    def fake_api(method, path, body=None, *args, **kwargs):
        calls.append((method, path, body))
        if method == 'POST' and path == '/api/talents':
            return {'duplicate': True, 'can_update': True, 'id': 'tal_sq_2a48963096'}
        return {'ok': True}

    monkeypatch.setattr(bw, 'api', fake_api)
    bw._run_collect_impl({
        'id': 'followers-dom-priority-test', 'name': '海乐同鞋靴箱包梅',
        'douyin_id': '87982709172', 'only_empty': True,
    })
    put = next(body for method, path, body in calls
               if method == 'PUT' and path == '/api/talents/tal_sq_2a48963096')
    assert put['followers'] == 3035
    assert put['__preserve_raw_existing'] is True
    assert '__suspect_cache' not in put


@pytest.mark.parametrize('fields,expected_code', [
    ({'name': '海贸箱包有限公司', 'total_products': 22, 'total_shops': 2}, 'merchant'),
    ({'name': '普通达人', 'total_products': 20, 'total_shops': 3}, 'few_shops'),
])
def test_exclusion_finishes_without_analysis_post_or_put(monkeypatch, tmp_path,
                                                          fields, expected_code):
    calls, jobs = [], []
    monkeypatch.setattr(bw, '_job_set', lambda cid, **kw: jobs.append((cid, kw)))
    monkeypatch.setattr(bw, 'ARCHIVE_DIR', tmp_path)
    monkeypatch.setattr(bw, 'collect_pipeline', lambda *args: {
        'tabs_dom': {}, 'xhr_dump': {}, 'shots': [],
        'profile_identity': {},
    })
    monkeypatch.setattr(bw, 'extract_fields', lambda *args: dict(fields, followers=10000))
    monkeypatch.setattr(bw, '_vision_extract_fields', lambda shots: {})
    monkeypatch.setattr(bw, 'summarize_for_notes', lambda fields: '')
    monkeypatch.setattr(bw, 'analyze_talent', lambda fields: (_ for _ in ()).throw(
        AssertionError('排除对象不应再调用合作评估')))
    monkeypatch.setattr(bw._talent_exclusion, 'apply_by_douyin', lambda *args: [])
    monkeypatch.setattr(bw, 'BROWSER', type('FakeBrowser', (), {'page': None})())

    def fake_api(method, path, *args, **kwargs):
        calls.append((method, path))
        return {'ok': True}

    monkeypatch.setattr(bw, 'api', fake_api)
    bw._run_collect_impl({'id': f'exclusion-{expected_code}', 'name': fields['name'],
                          'douyin_id': 'did-exclusion', 'only_empty': False})
    assert calls
    assert all(path != '/api/talents' and not path.startswith('/api/talents/')
               for _method, path in calls)
    assert jobs[-1][1]['status'] == 'done'
    assert jobs[-1][1]['excluded']['code'] == expected_code
    assert (tmp_path / f'daren_{fields["name"]}.json').exists()
