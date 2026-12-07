# -*- coding: utf-8 -*-
"""只补空守卫 + 详情采集风控闸（2026-12-07 灰层补采前置）。"""
import pytest

import buyin_worker as bw


def test_fill_empty_body_has_no_overwrite_or_refresh_channel():
    body = bw._collect_put_body({'category': '服饰', 'followers': 120000}, True, False)
    assert body == {'category': '服饰', 'followers': 120000}
    assert '__overwrite_mode' not in body
    assert '__refresh_fields' not in body


def test_default_collect_body_still_overwrites_with_history():
    body = bw._collect_put_body({'category': '服饰'}, False, False)
    assert body['__overwrite_mode'] == 'collect'
    assert body['__refresh_fields'] == bw.COLLECT_REFRESH_FIELDS


def test_only_empty_mode_survives_worker_restart_via_requester():
    queued = {'requester': bw.COLLECT_REQUESTER_FILL_EMPTY}
    assert bw._collect_only_empty(queued) is True
    body = bw._collect_put_body({'followers': 120000}, bw._collect_only_empty(queued))
    assert '__overwrite_mode' not in body
    assert '__refresh_fields' not in body


def test_suspect_marker_is_kept_in_fill_empty_mode():
    body = bw._collect_put_body({'followers': 99}, True, True)
    assert body['__suspect_cache'] is True
    assert '__overwrite_mode' not in body


def test_risk_signal_aborts_instead_of_retrying(monkeypatch):
    monkeypatch.setattr(bw, '_square_risk_dom', lambda page: True)
    with pytest.raises(bw.SquareRiskBlocked, match='立即停止'):
        bw._assert_collect_page_safe(object())
