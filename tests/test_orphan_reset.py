# -*- coding: utf-8 -*-
"""孤儿单自动复位（§235 backlog 落地，老大「不漏单」验收条）。

queue_loop 只扫 status='pending'；重启后遗留 'collecting' 的行永远冻结。
_orphan_reset_sweep 在轮询启动前把「本进程启动之前的 collecting 行」
复位为 pending + 留痕。本文件打桩临时 DB，不碰生产库。
"""
import sqlite3
import time

import pytest

import buyin_worker as bw

_SCHEMA = """
CREATE TABLE talent_collects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    douyin_id TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    talent_id TEXT DEFAULT '',
    error TEXT DEFAULT '',
    requester TEXT DEFAULT '',
    attempts INTEGER DEFAULT 0,
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
)
"""


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / 'test.db'
    conn = sqlite3.connect(str(db))
    conn.execute(_SCHEMA)
    conn.commit()
    conn.close()
    monkeypatch.setattr(bw, 'DB_PATH', db)
    return db


def _insert(db, cid, status, created_at):
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO talent_collects (id, name, status, created_at) "
        "VALUES (?, ?, ?, ?)", (cid, '测试' + cid, status, created_at))
    conn.commit()
    conn.close()


def _rows(db):
    conn = sqlite3.connect(str(db))
    out = conn.execute(
        "SELECT id, status, error FROM talent_collects ORDER BY id").fetchall()
    conn.close()
    return out


def test_old_collecting_reset_to_pending(tmp_db):
    """启动前遗留的 collecting → pending + 留痕（12-10 吉他妈妈案的机制修复）。"""
    past = int(time.time() * 1000) - 3600_000
    _insert(tmp_db, 'old_stuck', 'collecting', past)
    n = bw._orphan_reset_sweep()
    assert n == 1
    rows = dict((r[0], r[1]) for r in _rows(tmp_db))
    assert rows['old_stuck'] == 'pending'
    errs = dict((r[0], r[2]) for r in _rows(tmp_db))
    assert 'orphan-reset' in errs['old_stuck']


def test_newer_collecting_not_touched(tmp_db):
    """本进程启动后才出现的 collecting 行不复位（防与看门狗超时收尾竞态）。"""
    future = int(time.time() * 1000) + 60_000
    _insert(tmp_db, 'fresh_live', 'collecting', future)
    n = bw._orphan_reset_sweep()
    assert n == 0
    rows = dict((r[0], r[1]) for r in _rows(tmp_db))
    assert rows['fresh_live'] == 'collecting'


def test_other_statuses_not_touched(tmp_db):
    """pending/failed/done 一律不动。"""
    past = int(time.time() * 1000) - 3600_000
    for cid, st in (('p1', 'pending'), ('f1', 'failed'), ('d1', 'done')):
        _insert(tmp_db, cid, st, past)
    n = bw._orphan_reset_sweep()
    assert n == 0
    rows = dict((r[0], r[1]) for r in _rows(tmp_db))
    assert rows == {'p1': 'pending', 'f1': 'failed', 'd1': 'done'}


def test_mixed_batch_only_old_collecting(tmp_db):
    """混合批次：只复位老的 collecting，其余原样。"""
    past = int(time.time() * 1000) - 3600_000
    future = int(time.time() * 1000) + 60_000
    _insert(tmp_db, 'a_old_collecting', 'collecting', past)
    _insert(tmp_db, 'b_new_collecting', 'collecting', future)
    _insert(tmp_db, 'c_old_pending', 'pending', past)
    _insert(tmp_db, 'd_old_failed', 'failed', past)
    n = bw._orphan_reset_sweep()
    assert n == 1
    rows = dict((r[0], r[1]) for r in _rows(tmp_db))
    assert rows['a_old_collecting'] == 'pending'
    assert rows['b_new_collecting'] == 'collecting'
    assert rows['c_old_pending'] == 'pending'
    assert rows['d_old_failed'] == 'failed'
