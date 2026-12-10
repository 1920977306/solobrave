# -*- coding: utf-8 -*-
"""采集看门狗守卫 v2（2026-12-10 live 修正后架构）。

v1（12-09）把采集体放进单线程池离线程执行——playwright sync API 线程亲和性
被无视：轻则 "Cannot switch to a different thread"（12-10 20:05 首单实锤），
重则 CDP 调用永久挂起、连监督器带浏览器线程一起僵死（吉他妈妈单卡 25 分钟）。
v2：体回浏览器线程，旁路监督线程守超时（Event.wait 自带超时，不被体拖死），
超时 pkill 让体抛 TargetClosed 解阻，状态原因以看门狗为准。

本文件 monkeypatch 隔离，不碰真浏览器 / 生产 HTTP。
"""
import threading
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
    monkeypatch.setattr(bw, '_WATCHDOG_TIMED_OUT', set())
    monkeypatch.setattr(bw, '_WATCHDOG_REASONS', {})
    monkeypatch.setattr(bw, '_SHOT_RESULT', {})
    return calls


def _run(monkeypatch, body, cid='tcr_test1'):
    monkeypatch.setattr(bw, '_collect_body', body)
    bw._run_collect_impl({'id': cid, 'name': '测试达人', 'douyin_id': 'dy1'})
    return bw.JOBS.get(cid, {})


def test_body_runs_on_browser_thread(monkeypatch, _isolate):
    """v1 回归守卫：体必须与监督器同线程（playwright 线程亲和性，12-10 live 实锤）。"""
    caller = threading.get_ident()
    ran_on = []
    _run(monkeypatch, lambda row: ran_on.append(threading.get_ident()))
    assert ran_on == [caller]


def test_fast_body_no_watchdog_action(monkeypatch, _isolate):
    job = _run(monkeypatch, lambda row: bw._job_set(row['id'], status='done'))
    assert job.get('status') == 'done'
    assert bw._watchdog_consecutive == 0
    assert not any('failed' in str(c[0]) for c in _isolate)


def test_hang_body_marked_failed_with_shot_path(monkeypatch, _isolate):
    def hang(row):
        time.sleep(4)  # 超过 WATCHDOG_TIMEOUT=1s → 监督器判超时
    job = _run(monkeypatch, hang)
    assert job.get('status') == 'failed'
    assert '看门狗超时' in (job.get('error') or '')
    assert '/fake/watchdog-tcr_test1.png' in job['error']
    assert bw._watchdog_consecutive == 1
    # 超时原因不被体的收尾覆盖（TIMED_OUT 标记已清，留给下一单）
    assert 'tcr_test1' not in bw._WATCHDOG_TIMED_OUT


def test_body_error_after_timeout_does_not_overwrite_reason(monkeypatch, _isolate):
    """体被 pkill 解阻后以异常收尾，状态原因仍以看门狗为准（wrapper finally 重写）。"""
    def hang_then_error(row):
        time.sleep(4)
        try:
            raise RuntimeError('TargetClosedError: browser has been closed')
        except RuntimeError as e:
            # 模拟真 body 的内部异常收尾：先写自己的失败原因（覆盖竞态来源）
            bw._job_set(row['id'], status='failed', error=str(e))
    job = _run(monkeypatch, hang_then_error)
    assert job.get('status') == 'failed'
    assert '看门狗超时' in job['error']
    assert 'TargetClosedError' not in job['error']


def test_three_consecutive_hangs_stop_batch(monkeypatch, _isolate):
    for i in range(3):
        _run(monkeypatch, lambda row: time.sleep(4), cid=f'tcr_t{i}')
    assert bw._watchdog_stop_batch is True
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
