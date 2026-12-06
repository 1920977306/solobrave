# -*- coding: utf-8 -*-
"""达人库分层 + 合作导入守卫（派单-达人库分层与合作导入.md 一期验收）。

构造测试 CSV/行数组，验四件事：
  1. 迁移：存量回填 prospect + 璐妈妈旧号归档桩 + 三表建成（幂等）
  2. 幂等：同一批导两次，第二次全部走更新，partner 总数不变
  3. 去重：按抖音号不按昵称
  4. 冲突分流：抖音号为空 / 昵称同抖音号不同 → 进待确认队列，不静默丢弃
"""
import json
import sqlite3

import talent_tier as tt


def _mk_conn():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE talents (
        id TEXT PRIMARY KEY, name TEXT DEFAULT '', douyin_id TEXT DEFAULT '',
        followers INTEGER DEFAULT 0, category TEXT DEFAULT '',
        status TEXT DEFAULT 'active', created_by TEXT DEFAULT '',
        created_at INTEGER, updated_at INTEGER)''')
    return conn


CSV_GOOD = (
    '抖音号,昵称,首次合作时间,最近合作时间,合作订单数,累计GMV,累计结算,合作类目,合作商品TOP3,当前状态,微信\n'
    'dy001,测试达人甲,2026-01-01,2026-11-01,12,120000,8000,鞋靴、服饰,商品A、商品B,在跑,wx001\n'
    'dy002,测试达人乙,2026-03-01,2026-10-01,3,30000,2000,美妆,,已停,wx002\n'
)


# ── 1. 迁移幂等 + 存量回填 + 璐妈妈归档桩 ──

def test_ensure_schema_backfills_and_lumama_stub():
    conn = _mk_conn()
    conn.execute("INSERT INTO talents (id, name, douyin_id) VALUES ('t1','甲','dy_t1')")
    conn.execute("INSERT INTO talents (id, name, douyin_id) VALUES ('t2','乙','dy_t2')")
    tt.ensure_tier_schema(conn, now_ms=1000)
    rows = {r['id']: r for r in conn.execute('SELECT * FROM talents').fetchall()}
    assert rows['t1']['tier'] == 'prospect'
    assert rows['t2']['tier'] == 'prospect'
    # 璐妈妈归档桩：旧号 lumama520 单独存在、archived、备注到位
    stub = conn.execute(
        "SELECT * FROM talents WHERE douyin_id='lumama520'").fetchone()
    assert stub is not None
    assert stub['tier'] == 'archived'
    assert 'Hanlulu16888888' in stub['contact_note']
    # 留痕
    hist = conn.execute(
        'SELECT * FROM talent_tier_history WHERE talent_id=?', (stub['id'],)).fetchall()
    assert len(hist) == 1 and hist[0]['new_tier'] == 'archived'
    # 幂等：再跑一遍不产生第二个桩、不留第二条痕
    tt.ensure_tier_schema(conn, now_ms=2000)
    assert conn.execute(
        "SELECT COUNT(*) FROM talents WHERE douyin_id='lumama520'").fetchone()[0] == 1
    assert conn.execute(
        'SELECT COUNT(*) FROM talent_tier_history').fetchone()[0] == 1


def test_ensure_schema_preserves_existing_tier():
    conn = _mk_conn()
    tt.ensure_tier_schema(conn, now_ms=1000)
    conn.execute("UPDATE talents SET tier='partner' WHERE douyin_id='lumama520'")
    tt.ensure_tier_schema(conn, now_ms=2000)  # 不得把已有 tier 冲回 prospect
    assert conn.execute(
        "SELECT tier FROM talents WHERE douyin_id='lumama520'").fetchone()[0] == 'partner'


# ── 2. 幂等：同一文件导两次，总数不变、全走更新 ──

def test_import_is_idempotent():
    conn = _mk_conn()
    rows, _ = tt.parse_import_csv(CSV_GOOD)
    s1 = tt.import_partner_rows(conn, rows, 'batch1', now_ms=1000)
    assert s1['created'] == 2 and s1['updated'] == 0
    n_after_1 = conn.execute(
        "SELECT COUNT(*) FROM talents WHERE tier='partner'").fetchone()[0]
    s2 = tt.import_partner_rows(conn, rows, 'batch1-replay', now_ms=2000)
    # 第二次：全部按抖音号命中 → 更新，不新建
    assert s2['created'] == 0 and s2['updated'] == 2
    n_after_2 = conn.execute(
        "SELECT COUNT(*) FROM talents WHERE tier='partner'").fetchone()[0]
    assert n_after_1 == n_after_2 == 2
    # 批次记录两笔
    assert conn.execute('SELECT COUNT(*) FROM talent_import_batches').fetchone()[0] == 2


# ── 3. 去重按抖音号不按昵称；更新不碰采集字段 ──

def test_import_updates_existing_by_douyin_and_keeps_collect_fields():
    conn = _mk_conn()
    tt.ensure_tier_schema(conn, now_ms=1000)
    # 库里已有同抖音号采集档（昵称不同——撞名不许按昵称去重冲掉它）
    conn.execute(
        "INSERT INTO talents (id, name, douyin_id, followers, category, tier, status)"
        " VALUES ('tal_old','老名字甲','dy001', 50000, '鞋靴箱包', 'prospect', 'active')")
    rows, _ = tt.parse_import_csv(CSV_GOOD)
    stats = tt.import_partner_rows(conn, rows, 'b', now_ms=2000)
    # dy001 命中更新（不新建）、dy002 新建
    assert stats['created'] == 1 and stats['updated'] == 1
    r = conn.execute("SELECT * FROM talents WHERE douyin_id='dy001'").fetchone()
    assert r['id'] == 'tal_old'              # 原地更新，不产生第二条
    assert r['tier'] == 'partner'
    assert r['coop_order_count'] == 12
    assert abs(r['coop_gmv'] - 120000) < 0.01
    assert json.loads(r['coop_categories']) == ['鞋靴', '服饰']
    assert r['contact_wechat'] == 'wx001'
    # 采集字段一个手指不动
    assert r['followers'] == 50000
    assert r['category'] == '鞋靴箱包'
    assert r['name'] == '老名字甲'
    # tier 留痕：prospect→partner 写进历史
    hist = conn.execute(
        "SELECT * FROM talent_tier_history WHERE talent_id='tal_old'").fetchall()
    assert any(h['old_tier'] == 'prospect' and h['new_tier'] == 'partner' for h in hist)


# ── 4. 冲突分流：空抖音号 / 疑似同人 进待确认队列 ──

def test_import_conflicts_go_to_pending_not_silently_dropped():
    conn = _mk_conn()
    tt.ensure_tier_schema(conn, now_ms=1000)
    # 库里已有「璐妈妈」档（新号），导入一行昵称相同但抖音号不同的
    conn.execute(
        "INSERT INTO talents (id, name, douyin_id, tier) VALUES ('tal_lm','璐妈妈','Hanlulu16888888','prospect')")
    rows = [
        {'douyin_id': '', 'name': '无名氏'},                        # 空抖音号
        {'douyin_id': 'dy_x1', 'name': '璐妈妈'},                   # 疑似同人
    ]
    stats = tt.import_partner_rows(conn, rows, 'b', now_ms=2000)
    assert stats['pending'] == 2 and stats['created'] == 1
    # 疑似同人：两条都建（绝不自动合并），新档 tier=partner
    both = conn.execute(
        "SELECT id, douyin_id FROM talents WHERE name='璐妈妈'").fetchall()
    assert len(both) == 2
    # 两条都进待确认队列（空抖音号 + 疑似同人），raw_row 可还原
    pend = tt.list_pending(conn)
    reasons = sorted(p['reason'] for p in pend)
    assert reasons == ['抖音号为空', '疑似同人']
    suspect = [p for p in pend if p['reason'] == '疑似同人'][0]
    assert '_same_name_ids' in suspect['raw_row']
    # 批次里 pending 计数对得上
    b = conn.execute('SELECT * FROM talent_import_batches').fetchone()
    assert b['pending_count'] == 2


def test_parse_csv_aliases_and_ignored():
    text = '抖音账号,达人昵称,累计结算\n dy009 , 丙 , 1500 \n,,\n, ,2500\n'  # 全空行跳过；有值但无抖音号无昵称→ignored
    rows, ignored = tt.parse_import_csv(text)
    assert ignored == 1 and len(rows) == 1
    assert rows[0]['douyin_id'] == 'dy009'   # 空白被strip
    assert rows[0]['coop_settle'] == '1500'


# ── 5. 待确认队列三种处理 ──

def test_resolve_pending_three_actions():
    conn = _mk_conn()
    tt.ensure_tier_schema(conn, now_ms=1000)
    conn.execute(
        "INSERT INTO talents (id, name, douyin_id, tier) VALUES ('tal_lm','璐妈妈','Hanlulu16888888','prospect')")
    stats = tt.import_partner_rows(conn, [
        {'douyin_id': '', 'name': '无名氏', 'coop_gmv': '999'},
        {'douyin_id': 'dy_x1', 'name': '璐妈妈', 'coop_order_count': '5'},
    ], 'b', now_ms=2000)
    pend = tt.list_pending(conn)
    p_empty = [p for p in pend if p['reason'] == '抖音号为空'][0]
    p_sus = [p for p in pend if p['reason'] == '疑似同人'][0]
    # 空抖音号不能确认新建
    r = tt.resolve_pending(conn, p_empty['id'], 'confirm_create', now_ms=3000)
    assert not r['ok']
    # 丢弃可以
    r = tt.resolve_pending(conn, p_empty['id'], 'discard', now_ms=3000)
    assert r['ok'] and conn.execute(
        'SELECT resolved FROM talent_import_pending WHERE id=?',
        (p_empty['id'],)).fetchone()[0] == 1
    # 疑似同人合并到已有新号档：合作字段写入 + tier→partner + 留痕
    r = tt.resolve_pending(conn, p_sus['id'], 'merge:tal_lm', now_ms=3000)
    assert r['ok'] and r['merged_into'] == 'tal_lm'
    lm = conn.execute("SELECT * FROM talents WHERE id='tal_lm'").fetchone()
    assert lm['coop_order_count'] == 5 and lm['tier'] == 'partner'
    assert conn.execute(
        "SELECT COUNT(*) FROM talent_tier_history WHERE talent_id='tal_lm'").fetchone()[0] == 1
    # 重复 resolve 拒绝（幂等）
    r = tt.resolve_pending(conn, p_sus['id'], 'discard', now_ms=4000)
    assert not r['ok']
    # 未处理队列清零
    assert tt.list_pending(conn) == []
