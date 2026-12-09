# -*- coding: utf-8 -*-
"""2026-12-09 非达人删除与低店铺数排除守卫。"""
import json
import sqlite3

import pytest

from scripts.apply_talent_exclusions import candidates
from tools import talent_exclusion as ex


@pytest.mark.parametrize('fields,code,action', [
    ({'name': '海贸箱包有限公司', 'total_products': 22, 'total_shops': 2}, 'merchant', 'delete'),
    ({'name': '普通达人', 'total_products': 0}, 'no_products', 'delete'),
    ({'name': '普通达人', 'product_count': 0}, 'no_products', 'delete'),
    ({'name': '普通达人', 'total_products': 20, 'total_shops': 1}, 'few_shops', 'archive'),
    ({'name': '普通达人', 'total_products': 20, 'total_shops': 4}, 'few_shops', 'archive'),
])
def test_classify_excludes(fields, code, action):
    rule = ex.classify(fields)
    assert rule['code'] == code
    assert rule['action'] == action


@pytest.mark.parametrize('fields', [
    {'name': '普通达人'},
    {'name': '普通达人', 'total_products': None, 'total_shops': None},
    {'name': '普通达人', 'total_products': 0, 'total_shops': 0},  # 由商品 0 删除，不误解店铺 0
    {'name': '普通达人', 'total_products': 20, 'total_shops': 0},
    {'name': '普通达人', 'total_products': 20, 'total_shops': 5},
    {'name': '七月姐姐', 'total_products': 20, 'total_shops': 20},
])
def test_missing_or_valid_values_do_not_get_few_shop_rule(fields):
    rule = ex.classify(fields)
    if fields.get('total_products') == 0:
        assert rule['code'] == 'no_products'
    else:
        assert rule is None


def test_no_data_requires_every_nonempty_tab_explicit():
    fields = {'name': '普通达人'}
    assert ex.classify(fields, {'概览': '暂无数据', '带货': '暂无带货数据'})['code'] == 'no_data'
    assert ex.classify(fields, {'概览': '商品 20 个', '直播': '暂无数据'}) is None
    assert ex.classify(fields, {}) is None


def _db(tmp_path, with_deal=False):
    path = tmp_path / 'test.db'
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE talents (
        id TEXT PRIMARY KEY, name TEXT, douyin_id TEXT, tier TEXT,
        contact_note TEXT, coop_status TEXT, tier_changed_at TEXT, updated_at INTEGER,
        total_products INTEGER DEFAULT 0, product_count INTEGER DEFAULT 0,
        total_shops INTEGER DEFAULT 0)''')
    conn.execute('''CREATE TABLE talent_tier_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, talent_id TEXT, old_tier TEXT,
        new_tier TEXT, reason TEXT, source TEXT, changed_at TEXT)''')
    conn.execute('''CREATE TABLE talent_field_marks (
        talent_id TEXT, field TEXT, tier TEXT, source TEXT, at INTEGER)''')
    conn.execute('''CREATE TABLE talent_field_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, talent_id TEXT, field TEXT,
        old_value TEXT, new_value TEXT, source TEXT, changed_at INTEGER)''')
    conn.execute('CREATE TABLE product_talent_match (id TEXT, talent_id TEXT)')
    conn.execute('CREATE TABLE talent_collects (id TEXT, talent_id TEXT)')
    conn.execute('CREATE TABLE talent_recommendations (rec_id TEXT, talent_id TEXT)')
    conn.execute('CREATE TABLE deals (id TEXT, talent_id TEXT)')
    conn.execute('CREATE TABLE talent_follow_ups (id TEXT, talent_id TEXT)')
    conn.execute("INSERT INTO talents (id,name,douyin_id,tier,total_products,total_shops) "
                 "VALUES ('t1','测试公司有限公司','did1','prospect',0,0)")
    conn.execute("INSERT INTO talent_field_marks VALUES ('t1','total_products','实测','test',1)")
    conn.execute("INSERT INTO talent_field_history (talent_id,field) VALUES ('t1','followers')")
    conn.execute("INSERT INTO product_talent_match VALUES ('m1','t1')")
    conn.execute("INSERT INTO talent_collects VALUES ('c1','t1')")
    conn.execute("INSERT INTO talent_recommendations VALUES ('r1','t1')")
    if with_deal:
        conn.execute("INSERT INTO deals VALUES ('d1','t1')")
    conn.commit()
    return conn


def test_hard_delete_backs_up_and_removes_candidate(tmp_path):
    conn = _db(tmp_path)
    rule = ex.classify({'name': '测试公司有限公司'})
    result = ex.apply_to_talent(conn, 't1', rule, tmp_path / 'audit')
    conn.commit()
    assert result['status'] == 'deleted'
    assert conn.execute('SELECT COUNT(*) FROM talents').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM talent_field_marks').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM talent_field_history').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM product_talent_match').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM talent_collects').fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM talent_recommendations').fetchone()[0] == 0
    backup = json.loads(open(result['backup'], encoding='utf-8').read())
    assert backup['talent']['id'] == 't1'
    assert backup['related']['talent_field_marks'][0]['tier'] == '实测'
    assert backup['related']['talent_collects'][0]['id'] == 'c1'
    assert backup['related']['talent_recommendations'][0]['rec_id'] == 'r1'
    conn.close()


def test_existing_deal_blocks_hard_delete(tmp_path):
    conn = _db(tmp_path, with_deal=True)
    rule = ex.classify({'name': '测试公司有限公司'})
    result = ex.apply_to_talent(conn, 't1', rule, tmp_path / 'audit')
    assert result['status'] == 'protected'
    assert conn.execute('SELECT COUNT(*) FROM talents').fetchone()[0] == 1
    conn.close()


def test_few_shops_archives_without_deleting(tmp_path):
    conn = _db(tmp_path)
    rule = {'action': 'archive', 'code': 'few_shops', 'reason': '合作店铺实测 3 家，不合作'}
    result = ex.apply_to_talent(conn, 't1', rule, tmp_path / 'audit')
    conn.commit()
    row = conn.execute('SELECT tier,coop_status,contact_note FROM talents WHERE id="t1"').fetchone()
    assert result['status'] == 'archived'
    assert row['tier'] == 'archived'
    assert row['coop_status'] == '不合作'
    assert '3 家' in row['contact_note']
    hist = conn.execute('SELECT old_tier,new_tier,source FROM talent_tier_history').fetchone()
    assert tuple(hist) == ('prospect', 'archived', ex.SOURCE)
    conn.close()


def test_cleanup_scan_does_not_treat_unmeasured_zero_as_real(tmp_path):
    conn = _db(tmp_path)
    conn.execute("INSERT INTO talents (id,name,douyin_id,tier,total_products,total_shops) "
                 "VALUES ('t2','普通达人','did2','prospect',0,3)")
    # t1 是公司名直接命中；t2 商品/店铺未实测，不能因默认 0 或 3 误排除。
    items = candidates(conn)
    assert [i['id'] for i in items] == ['t1']
    conn.execute("INSERT INTO talent_field_marks VALUES ('t2','total_shops','实测','page',2)")
    conn.execute("INSERT INTO talent_field_marks VALUES ('t2','total_products','估算','fallback',2)")
    items = candidates(conn)
    assert [i['id'] for i in items] == ['t1', 't2']
    assert items[1]['classification']['action'] == 'archive'
    conn.close()
