# -*- coding: utf-8 -*-
"""field_marks.py — P0-1 字段可信度标记（2026-12-07 A边，老大令复工）。

四档（p0-1-field-credibility-2026-11-29.md 基线定义）：
  实测 = 有直接平台读取/人工核验证据
  估算 = 推断/兜底回填（suspect 降级写入）
  过期 = 有值但无来源记录（展示层按「待核」翻译，不当真值）
  空   = NULL/空串/哨兵零（读取时推导，不落库）
另有野值闸：level 白名单 {1-5, L1-L5, LV1-LV5}，非法值写入直接 400（守卫二）。

存储：talent_field_marks(talent_id, field, tier, source, at) —— 比 JSON 列好做全库迁移统计。
写入纪律：所有字段变更经 PUT /api/talents/:id 单一写入闸时自动落标（source 从写入模式推定，
  绝不空 source）；采集覆盖/硬刷新=实测，suspect 降级=估算，人工后台编辑=实测(人工核验)。
"""
import re
import time

LEVEL_OK_RE = re.compile(r'^(LV|L)?[1-5]$', re.I)


def level_ok(v):
    """level 白名单闸：空/None 放行（空=未采集），非空必须 LV1-LV5 形态。"""
    if v is None:
        return True
    s = str(v).strip()
    if not s:
        return True
    return bool(LEVEL_OK_RE.match(s))


def ensure_marks_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS talent_field_marks (
        talent_id TEXT NOT NULL,
        field TEXT NOT NULL,
        tier TEXT NOT NULL,
        source TEXT NOT NULL,
        at INTEGER NOT NULL,
        PRIMARY KEY (talent_id, field)
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_tfm_tier ON talent_field_marks(tier)')


def write_marks(conn, talent_id, fields, tier, source, at=None):
    """逐字段 upsert 标记。source 为空直接抛错（守卫一：缺来源的写入拒收）。"""
    if not source:
        raise ValueError('field_marks 写入必须带 source')
    if tier not in ('实测', '估算', '过期'):
        raise ValueError(f'非法 tier: {tier}')
    at = at or int(time.time() * 1000)
    conn.executemany(
        'INSERT INTO talent_field_marks (talent_id, field, tier, source, at) VALUES (?,?,?,?,?) '
        'ON CONFLICT(talent_id, field) DO UPDATE SET tier=excluded.tier, '
        'source=excluded.source, at=excluded.at',
        [(talent_id, f, tier, source, at) for f in fields])


def read_marks(conn, talent_id):
    """{field: {tier, source, at}} —— GET 详情透出，展示层翻译用。"""
    rows = conn.execute(
        'SELECT field, tier, source, at FROM talent_field_marks WHERE talent_id = ?',
        (talent_id,)).fetchall()
    return {r['field']: {'tier': r['tier'], 'source': r['source'], 'at': r['at']} for r in rows}
