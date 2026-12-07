# -*- coding: utf-8 -*-
"""P0-1 字段可信度标记单测（field_marks.py）。
覆盖：level 白名单闸（守卫二）、标记 upsert/读取、缺 source 拒收（守卫一）、非法 tier 拒收。
跑法: PYTHONPATH=. .venv-test/bin/pytest tests/test_field_marks.py -q"""
import sqlite3

import pytest

import field_marks as fm


# ── level 白名单闸 ─────────────────────────────────────────────
@pytest.mark.parametrize('v', ['LV1', 'LV2', 'LV3', 'LV4', 'LV5',
                               'L1', 'L5', '1', '5', 'lv3', ' lv2 ',
                               '', None, '  '])
def test_level_ok_pass(v):
    assert fm.level_ok(v) is True


@pytest.mark.parametrize('v', ['LV0', 'LV6', 'LV9', '0', '6', '10', 'LV',
                               '金牌', 'lv10', 'L0', 'LV1.5', 'LV-1'])
def test_level_ok_reject(v):
    assert fm.level_ok(v) is False


# ── 标记读写 ──────────────────────────────────────────────────
@pytest.fixture()
def conn():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    fm.ensure_marks_schema(c)
    yield c
    c.close()


def test_write_and_read_marks(conn):
    fm.write_marks(conn, 'tal_x', ['followers', 'total_products'], '实测', 'collect_overwrite', at=1000)
    m = fm.read_marks(conn, 'tal_x')
    assert m['followers'] == {'tier': '实测', 'source': 'collect_overwrite', 'at': 1000}
    assert m['total_products']['tier'] == '实测'


def test_upsert_overwrites_tier(conn):
    fm.write_marks(conn, 'tal_x', ['followers'], '估算', 'put_merge|suspect', at=1000)
    fm.write_marks(conn, 'tal_x', ['followers'], '实测', 'collect_overwrite', at=2000)
    m = fm.read_marks(conn, 'tal_x')
    assert m['followers']['tier'] == '实测'
    assert m['followers']['at'] == 2000


def test_marks_isolated_per_talent(conn):
    fm.write_marks(conn, 'tal_a', ['followers'], '实测', 'collect_overwrite')
    fm.write_marks(conn, 'tal_b', ['followers'], '估算', 'put_merge')
    assert fm.read_marks(conn, 'tal_a')['followers']['tier'] == '实测'
    assert fm.read_marks(conn, 'tal_b')['followers']['tier'] == '估算'


def test_empty_source_rejected(conn):
    with pytest.raises(ValueError):
        fm.write_marks(conn, 'tal_x', ['followers'], '实测', '')


def test_bad_tier_rejected(conn):
    with pytest.raises(ValueError):
        fm.write_marks(conn, 'tal_x', ['followers'], '瞎编', 'collect_overwrite')
