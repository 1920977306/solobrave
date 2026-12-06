# -*- coding: utf-8 -*-
"""达人库分层 + 合作达人导入（派单-达人库分层与合作导入.md，一期骨架）。

三层 tier: partner(合作过) / prospect(候选) / archived(归档)。
本模块是导入与分层的**唯一事实来源**：
  - ensure_tier_schema(conn)      幂等建列/建表/存量回填/璐妈妈旧号归档桩
  - parse_import_csv(text)        11 列模板 CSV → 行 dict 列表
  - import_partner_rows(conn, rows, batch_label, actor)  导入主逻辑（幂等/去重/冲突分流）
  - resolve_pending(conn, pending_id, action, actor, douyin_id)  待确认队列逐条处理

铁律（派单 §四/§七）：
  - 导入**只写合作字段**（coop_*/first_coop_at/last_coop_at/contact_wechat），不碰采集字段
  - 去重**按抖音号不按昵称**
  - 昵称相同抖音号不同 → 两条都建 + 进待确认队列（疑似同人），**绝不自动合并**
  - 抖音号为空 → 进待确认队列，不静默丢弃
  - 任何 tier 变更写 talent_tier_history 留痕
  - 一期不导真数据、不清空、不改采集管道、不动推荐逻辑
"""
import csv
import io
import json
import re
import time

TIER_PARTNER = 'partner'
TIER_PROSPECT = 'prospect'
TIER_ARCHIVED = 'archived'
TIERS = (TIER_PARTNER, TIER_PROSPECT, TIER_ARCHIVED)

# 派单 §3.1：tier 2 列 + 合作字段 10 列（老大口径「12 个合作字段」，文档列出的语义共 10 个，语义为准）
TIER_NEW_COLUMNS = [
    ('tier', "TEXT DEFAULT 'prospect'"),
    ('tier_changed_at', "TEXT DEFAULT ''"),
    ('first_coop_at', "TEXT DEFAULT ''"),
    ('last_coop_at', "TEXT DEFAULT ''"),
    ('coop_order_count', 'INTEGER DEFAULT 0'),
    ('coop_gmv', 'REAL DEFAULT 0'),
    ('coop_settle', 'REAL DEFAULT 0'),
    ('coop_categories', "TEXT DEFAULT '[]'"),
    ('coop_products', "TEXT DEFAULT '[]'"),
    ('coop_status', "TEXT DEFAULT ''"),
    ('contact_wechat', "TEXT DEFAULT ''"),
    ('contact_note', "TEXT DEFAULT ''"),
]

# 导入只许写的合作字段（采集字段一个手指不动）
COOP_WRITABLE_FIELDS = (
    'first_coop_at', 'last_coop_at', 'coop_order_count', 'coop_gmv', 'coop_settle',
    'coop_categories', 'coop_products', 'coop_status', 'contact_wechat',
)

# CSV 模板 11 列（派单 §4.1）：列名别名 → 行 dict 键
CSV_COLUMN_ALIASES = {
    'douyin_id': ['抖音号', '抖音账号', 'dy号'],
    'name': ['昵称', '达人昵称'],
    'first_coop_at': ['首次合作时间', '首次合作'],
    'last_coop_at': ['最近合作时间', '最近合作'],
    'coop_order_count': ['合作订单数', '订单数'],
    'coop_gmv': ['累计gmv', '累计GMV', 'GMV'],
    'coop_settle': ['累计结算', '结算'],
    'coop_categories': ['合作类目', '类目'],
    'coop_products': ['合作商品top3', '合作商品TOP3', '合作商品'],
    'coop_status': ['当前状态', '状态'],
    'contact_wechat': ['微信', '微信号'],
}

LUMAMA_OLD_DOUYIN = 'lumama520'
LUMAMA_NEW_DOUYIN = 'Hanlulu16888888'
LUMAMA_ARCHIVE_NOTE = '已换号至 Hanlulu16888888，旧档案作废'
LUMAMA_OLD_ROW_ID = 'tal_lumama_old_lumama520'


def _now_ms():
    return int(time.time() * 1000)


def _add_column_if_not_exists(conn, table, col, dtype):
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()]
    if col not in cols:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {dtype}')


def ensure_tier_schema(conn, now_ms=None):
    """幂等：加 tier 列 → 建三张表 → 存量回填 prospect → 璐妈妈旧号归档桩。
    每次 server 启动都跑，全部幂等，重复执行零副作用。"""
    now_ms = now_ms or _now_ms()
    for col, dtype in TIER_NEW_COLUMNS:
        _add_column_if_not_exists(conn, 'talents', col, dtype)
    conn.execute('''
        CREATE TABLE IF NOT EXISTS talent_tier_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            talent_id TEXT NOT NULL,
            old_tier TEXT,
            new_tier TEXT NOT NULL,
            reason TEXT,
            source TEXT,
            changed_at TEXT NOT NULL
        )
    ''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_tier_hist_talent ON talent_tier_history(talent_id)')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS talent_import_pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            raw_row TEXT NOT NULL,
            reason TEXT NOT NULL,
            resolved INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )
    ''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_tip_batch ON talent_import_pending(batch_id, resolved)')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS talent_import_batches (
            batch_id TEXT PRIMARY KEY,
            label TEXT DEFAULT '',
            total_rows INTEGER DEFAULT 0,
            created_count INTEGER DEFAULT 0,
            updated_count INTEGER DEFAULT 0,
            pending_count INTEGER DEFAULT 0,
            actor TEXT DEFAULT '',
            created_at INTEGER DEFAULT 0
        )
    ''')
    # 存量回填：凡 tier 为空的全部 prospect（一条不删；幂等——回填后不再命中）
    conn.execute(
        "UPDATE talents SET tier='prospect', tier_changed_at=? "
        "WHERE tier IS NULL OR tier=''", (str(now_ms),))
    # 璐妈妈旧号归档桩：11-28 改号是原地更新 douyin_id，旧号行不存在，
    # 立一条 archived 桩保住「旧号作废」的审计事实（tal_lumama 真值档案不动）。
    row = conn.execute(
        'SELECT id FROM talents WHERE douyin_id=?', (LUMAMA_OLD_DOUYIN,)).fetchone()
    if row is None:
        conn.execute(
            'INSERT INTO talents (id, name, douyin_id, tier, tier_changed_at, '
            'contact_note, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
            (LUMAMA_OLD_ROW_ID, '璐妈妈🍂（旧号·已作废）', LUMAMA_OLD_DOUYIN,
             TIER_ARCHIVED, str(now_ms), LUMAMA_ARCHIVE_NOTE, 'active', now_ms, now_ms))
        conn.execute(
            'INSERT INTO talent_tier_history (talent_id, old_tier, new_tier, reason, source, changed_at)'
            ' VALUES (?,?,?,?,?,?)',
            (LUMAMA_OLD_ROW_ID, None, TIER_ARCHIVED, LUMAMA_ARCHIVE_NOTE,
             'lumama_rename_20261128', str(now_ms)))


def parse_import_csv(text):
    """11 列模板 CSV → 行 dict 列表。列名按 CSV_COLUMN_ALIASES 匹配（大小写不敏感）。
    缺列不炸：能匹配的才进 dict；一行没有抖音号和昵称两列才跳过（返回时给 _ignored 计数）。"""
    reader = csv.reader(io.StringIO(text.strip()))
    rows = list(reader)
    if not rows:
        return [], 0
    header = [(h or '').strip() for h in rows[0]]
    # 列名归一：别名 → 标准键
    norm_cols = []
    for h in header:
        key = None
        h_low = h.lower()
        for k, aliases in CSV_COLUMN_ALIASES.items():
            if h_low in [a.lower() for a in aliases]:
                key = k
                break
        norm_cols.append(key)
    parsed, ignored = [], 0
    for r in rows[1:]:
        if not r or all(not (c or '').strip() for c in r):
            continue
        d = {}
        for i, key in enumerate(norm_cols):
            if key and i < len(r):
                d[key] = (r[i] or '').strip()
        if not d.get('douyin_id') and not d.get('name'):
            ignored += 1
            continue
        parsed.append(d)
    return parsed, ignored


def _set_tier(conn, talent_id, new_tier, reason, source, now_ms):
    """tier 变更统一出口：改字段 + 写 talent_tier_history（留痕铁律）。"""
    cur = conn.execute('SELECT tier FROM talents WHERE id=?', (talent_id,)).fetchone()
    if cur is None:
        return
    old_tier = cur[0]
    if old_tier == new_tier:
        return
    conn.execute(
        "UPDATE talents SET tier=?, tier_changed_at=? WHERE id=?",
        (new_tier, str(now_ms), talent_id))
    conn.execute(
        'INSERT INTO talent_tier_history (talent_id, old_tier, new_tier, reason, source, changed_at)'
        ' VALUES (?,?,?,?,?,?)',
        (talent_id, old_tier, new_tier, reason, source, str(now_ms)))


def _norm_list(text):
    """顿号/逗号分隔 → JSON 数组。"""
    if not text:
        return '[]'
    parts = [p.strip() for p in re.split(r'[、,，]', text) if p.strip()]
    return json.dumps(parts, ensure_ascii=False)


def _to_float(v):
    try:
        return float(str(v).replace(',', '').replace('¥', '').strip())
    except (ValueError, TypeError):
        return 0.0


def _to_int(v):
    try:
        return int(float(str(v).replace(',', '').strip()))
    except (ValueError, TypeError):
        return 0


def import_partner_rows(conn, rows, batch_label='', actor='admin', now_ms=None):
    """导入主逻辑（派单 §4.2/§4.3）。

    对每一行：
      抖音号为空            → 待确认队列(reason='抖音号为空')，不建记录
      抖音号精确匹配库里    → 只更新合作字段，tier→partner，计 updated（幂等关键）
      匹配不到但昵称撞库    → 新建 tier=partner + 进待确认队列(reason='疑似同人')
      全新                 → 新建 tier=partner，计 created

    返回统计 dict；batch 落 talent_import_batches。
    """
    now_ms = now_ms or _now_ms()
    ensure_tier_schema(conn, now_ms)
    batch_id = f'imp_{now_ms}'
    created = updated = pending_n = 0
    for d in rows:
        douyin = (d.get('douyin_id') or '').strip()
        name = (d.get('name') or '').strip()
        if not douyin:
            conn.execute(
                'INSERT INTO talent_import_pending (batch_id, raw_row, reason, resolved, created_at)'
                ' VALUES (?,?,?,0,?)',
                (batch_id, json.dumps(d, ensure_ascii=False), '抖音号为空', str(now_ms)))
            pending_n += 1
            continue
        # ① 抖音号精确匹配 → 只更新合作字段（不碰采集字段），tier→partner
        hit = conn.execute(
            "SELECT id, tier FROM talents WHERE douyin_id=? AND status!='archived' "
            'ORDER BY updated_at DESC LIMIT 1', (douyin,)).fetchone()
        if hit is not None:
            tid = hit[0]
            _apply_coop_fields(conn, tid, d)
            _set_tier(conn, tid, TIER_PARTNER, f'合作导入:{batch_label}', 'import', now_ms)
            updated += 1
            continue
        # ② 新建 tier=partner；昵称撞库（同人不同号）→ 疑似同人进待确认，不自动合并
        new_id = f'tal_imp_{douyin}'
        exists = conn.execute('SELECT id FROM talents WHERE id=?', (new_id,)).fetchone()
        if exists is None:
            # 先按 prospect 落库，再走 _set_tier 晋升 partner —— tier 变更必须留痕（验收6）
            conn.execute(
                'INSERT INTO talents (id, name, douyin_id, tier, tier_changed_at, status,'
                ' created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                (new_id, name, douyin, TIER_PROSPECT, str(now_ms), 'active',
                 actor, now_ms, now_ms))
            _apply_coop_fields(conn, new_id, d)
            _set_tier(conn, new_id, TIER_PARTNER, f'合作导入新建:{batch_label}', 'import', now_ms)
            created += 1
        else:
            # 同 id 已存在（极端：douyin_id 被改过）——按合作字段更新对待，幂等
            _apply_coop_fields(conn, new_id, d)
            updated += 1
        if name:
            same_name = conn.execute(
                'SELECT id FROM talents WHERE LOWER(name)=LOWER(?) AND douyin_id!=?',
                (name, douyin)).fetchall()
            if same_name:
                conn.execute(
                    'INSERT INTO talent_import_pending (batch_id, raw_row, reason, resolved, created_at)'
                    ' VALUES (?,?,?,0,?)',
                    (batch_id,
                     json.dumps({**d, '_same_name_ids': [r[0] for r in same_name]},
                                ensure_ascii=False),
                     '疑似同人', str(now_ms)))
                pending_n += 1
    conn.execute(
        'INSERT OR REPLACE INTO talent_import_batches'
        ' (batch_id, label, total_rows, created_count, updated_count, pending_count, actor, created_at)'
        ' VALUES (?,?,?,?,?,?,?,?)',
        (batch_id, batch_label, len(rows), created, updated, pending_n, actor, now_ms))
    return {
        'batch_id': batch_id, 'total': len(rows), 'created': created,
        'updated': updated, 'pending': pending_n,
    }


def _apply_coop_fields(conn, talent_id, d):
    """只写合作字段（COOP_WRITABLE_FIELDS 白名单），采集字段一个不动。"""
    sets, params = [], []
    if 'first_coop_at' in d:
        sets.append('first_coop_at=?'); params.append(d.get('first_coop_at') or '')
    if 'last_coop_at' in d:
        sets.append('last_coop_at=?'); params.append(d.get('last_coop_at') or '')
    if 'coop_order_count' in d:
        sets.append('coop_order_count=?'); params.append(_to_int(d.get('coop_order_count')))
    if 'coop_gmv' in d:
        sets.append('coop_gmv=?'); params.append(_to_float(d.get('coop_gmv')))
    if 'coop_settle' in d:
        sets.append('coop_settle=?'); params.append(_to_float(d.get('coop_settle')))
    if 'coop_categories' in d:
        sets.append('coop_categories=?'); params.append(_norm_list(d.get('coop_categories')))
    if 'coop_products' in d:
        sets.append('coop_products=?'); params.append(_norm_list(d.get('coop_products')))
    if 'coop_status' in d:
        sets.append('coop_status=?'); params.append(d.get('coop_status') or '')
    if 'contact_wechat' in d:
        sets.append('contact_wechat=?'); params.append(d.get('contact_wechat') or '')
    if sets:
        params.append(talent_id)
        conn.execute(f"UPDATE talents SET {', '.join(sets)} WHERE id=?", params)


def list_pending(conn, include_resolved=False):
    sql = 'SELECT * FROM talent_import_pending'
    if not include_resolved:
        sql += ' WHERE resolved=0'
    sql += ' ORDER BY id DESC'
    return [dict(r) for r in conn.execute(sql).fetchall()]


def resolve_pending(conn, pending_id, action, actor='admin', now_ms=None):
    """待确认队列逐条处理（派单 §4.4 三种）：
      confirm_create → 用 raw_row 建一条 partner 新档（抖音号补全后的人工确认新建）
      merge:<talent_id> → 把 raw_row 的合作字段写进指定已有达人
      discard → 丢弃（标 resolved，不建任何记录）
    """
    now_ms = now_ms or _now_ms()
    row = conn.execute(
        'SELECT * FROM talent_import_pending WHERE id=?', (pending_id,)).fetchone()
    if row is None:
        return {'ok': False, 'error': 'pending not found'}
    if row['resolved']:
        return {'ok': False, 'error': 'already resolved'}
    raw = json.loads(row['raw_row'])
    if action == 'confirm_create':
        douyin = (raw.get('douyin_id') or '').strip()
        if not douyin:
            return {'ok': False, 'error': '抖音号为空，不能确认新建——先补抖音号再导'}
        stats = import_partner_rows(conn, [{**raw}], 'pending确认新建', actor, now_ms)
        conn.execute('UPDATE talent_import_pending SET resolved=1 WHERE id=?', (pending_id,))
        return {'ok': True, 'result': stats}
    if action.startswith('merge:'):
        tid = action.split(':', 1)[1]
        hit = conn.execute('SELECT id FROM talents WHERE id=?', (tid,)).fetchone()
        if hit is None:
            return {'ok': False, 'error': f'达人 {tid} 不存在'}
        _apply_coop_fields(conn, tid, raw)
        _set_tier(conn, tid, TIER_PARTNER, '待确认队列合并', 'import_pending', now_ms)
        conn.execute('UPDATE talent_import_pending SET resolved=1 WHERE id=?', (pending_id,))
        return {'ok': True, 'merged_into': tid}
    if action == 'discard':
        conn.execute('UPDATE talent_import_pending SET resolved=1 WHERE id=?', (pending_id,))
        return {'ok': True, 'discarded': True}
    return {'ok': False, 'error': f'unknown action: {action}'}
