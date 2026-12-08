# -*- coding: utf-8 -*-
"""灰层补采脚本的空值口径与风控停批守卫。"""
from scripts import p0_2_backfill_gray as bg


def test_numeric_zero_strings_are_empty_sentinels():
    for value in (None, '', 0, 0.0, '0', '0.0', ' 0.00 ', '{}', '[]', {}, []):
        assert bg.is_empty_value(value) is True


def test_real_values_are_not_empty():
    for value in ('服饰', '120000', 120000, 0.5, '0.5'):
        assert bg.is_empty_value(value) is False


def test_platform_risk_and_exception_stop_batch():
    for text in ('验证码', '拖动滑块', '频控', '当前环境存在风险',
                 '浏览器连接异常', 'SquareRiskBlocked'):
        assert bg.RISK_RE.search(text)


def test_not_found_is_not_misclassified_as_platform_risk():
    assert not bg.RISK_RE.search('搜索结果中未找到达人')


def verify_target():
    return {'id': 'tal_x', 'contact_verdict': {'gray_kind': 'only_followers'}}


def test_verify_accepts_small_followers_drift_with_real_mark(monkeypatch):
    monkeypatch.setattr(bg, 'snapshot', lambda _id: (
        {'followers': 3035}, {'followers': {'tier': '实测', 'at': 101}}))
    monkeypatch.setattr(bg, 'archive_fields', lambda _cid: ({'followers': 3035}, {}))
    ok, note, after, _ = bg.verify_result(verify_target(), {'followers': 3047}, 100, 'cid')
    assert ok is True
    assert '漂移更新' in note
    assert after['followers'] == 3035


def test_verify_large_followers_drift_is_manual_review_not_overwrite(monkeypatch):
    monkeypatch.setattr(bg, 'snapshot', lambda _id: ({'followers': 4421}, {}))
    monkeypatch.setattr(bg, 'archive_fields', lambda _cid: ({'followers': 11320}, {}))
    ok, note, after, _ = bg.verify_result(verify_target(), {'followers': 4421}, 100, 'cid')
    assert ok is False
    assert note.startswith('needs_manual_review')
    assert '4421' in note and '11320' in note
    assert after['followers'] == 4421
