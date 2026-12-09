# -*- coding: utf-8 -*-
"""采集看门狗守卫（老大 2026-12-09 指令：单单 5 分钟硬超时/超时截图/连续 3 单停批）。"""
import time
import pytest
import buyin_worker as bw


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(bw, 'WATCHDOG_TIMEOUT', 1)
    monkeypatch.setattr(bw, '_watchdog_screenshot', lambda cid: f'/fake/watchdog-{cid}.png')
    monkeypatch.setattr(bw, '_watchdog_kill_browser', lambda: None)
    calls = []
    monkeypatch.setattr(bw, 'api', lambda *a, **k: calls.append((a, k)) or {'ok': True})
    monkeypatch.setattr(bw, '_watchdog_consecutive', 0)
    monkeypatch.setattr(bw, '_watchdog_stop_batch', False)
    monkeypatch.setattr(bw, '_WATCHDOG_EXECUTOR', None)
    return calls


def _run(monkeypatch, body, cid='tcr_test1'):
    monkeypatch.setattr(bw, '_collect_body', body)
    bw._run_collect_impl({'id': cid, 'name': '测试达人', 'douyin_id': 'dy1'})
    return bw.JOBS.get(cid, {})


def test_fast_body_no_watchdog_action(monkeypatch, _isolate):
    job = _run(monkeypatch, lambda row: bw._job_set(row['id'], status='done'))
    assert job.get('status') == 'done'
    assert bw._watchdog_consecutive == 0
    assert not any('failed' in str(c[0]) for c in _isolate)


def test_hang_body_marked_failed_with_shot_path(monkeypatch, _isolate):
    def hang(row):
        time.sleep(4)
    job = _run(monkeypatch, hang)
    assert job.get('status') == 'failed'
    assert '看门狗超时' in (job.get('error') or '')
    assert '/fake/watchdog-tcr_test1.png' in job['error']
    assert bw._watchdog_consecutive == 1


def test_three_consecutive_hangs_stop_batch(monkeypatch, _isolate):
    for i in range(3):
        _run(monkeypatch, lambda row: time.sleep(4), cid=f'tcr_t{i}')
    assert bw._watchdog_stop_batch is True
    # 第 4 单被停批拦截，体不再执行
    executed = []
    _run(monkeypatch, lambda row: executed.append(row['id']), cid='tcr_t4')
    assert executed == []
    job = bw.JOBS['tcr_t4']
    assert '停批' in (job.get('error') or '')


def test_watchdog_reset_recovers(monkeypatch, _isolate):
    for i in range(3):
        _run(monkeypatch, lambda row: time.sleep(4), cid=f'tcr_r{i}')
    assert bw._watchdog_stop_batch is True
    bw._watchdog_reset()
    assert bw._watchdog_stop_batch is False and bw._watchdog_consecutive == 0
