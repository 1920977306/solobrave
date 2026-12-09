#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""达人排除规则与执行闸（2026-12-09 老大口径）。

- 公司/店名、整页明确无数据、实测带货商品为 0：候选档案硬删除并留 JSON 备份。
- 实测合作店铺 1–4 家：移出候选，归档为「不合作」。
- 未采集/字段缺失不等于 0；已有合作单或跟进记录的档案不自动硬删。
"""
import json
import sqlite3
import time
from pathlib import Path

from tools import talent_merchant

SOURCE = 'talent_exclusion_20261209'
NO_DATA_MARKERS = ('暂无数据', '没有数据', '暂无带货数据', '没有带货数据')


def _number(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return float(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _explicit_no_data(tabs_dom):
    """所有非空 tab 都明确写无数据才成立；单个直播/视频空 tab 不算。"""
    texts = [str(v).strip() for v in (tabs_dom or {}).values() if str(v or '').strip()]
    return bool(texts) and all(any(m in text for m in NO_DATA_MARKERS) for text in texts)


def classify(fields, tabs_dom=None):
    """返回 None 或 {action, code, reason}；只使用本次页面明确提取到的值。"""
    fields = fields or {}
    name = fields.get('name')
    if talent_merchant.is_merchant_name(name):
        return {'action': 'delete', 'code': 'merchant',
                'reason': f'公司/店名账号，不是达人：{name}'}
    if _explicit_no_data(tabs_dom):
        return {'action': 'delete', 'code': 'no_data',
                'reason': '详情页全部数据区明确显示无数据，不是可合作达人'}
    product_key = 'total_products' if fields.get('total_products') is not None else 'product_count'
    products = _number(fields.get(product_key))
    if products == 0:
        return {'action': 'delete', 'code': 'no_products',
                'reason': '详情页带货商品数实测为 0，删除并跳过'}
    shops = _number(fields.get('total_shops'))
    if shops is not None and 1 <= shops <= 4:
        return {'action': 'archive', 'code': 'few_shops',
                'reason': f'合作店铺实测 {int(shops)} 家（1–4 家），不合作'}
    return None


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(conn, table, talent_id):
    if table not in _tables(conn):
        return []
    return [dict(r) for r in conn.execute(
        f'SELECT * FROM {table} WHERE talent_id=?', (talent_id,))]


def _write_backup(conn, row, classification, audit_dir):
    talent_id = row['id']
    tables = ('talent_field_marks', 'talent_field_history', 'talent_tier_history',
              'product_talent_match', 'talent_collects', 'talent_recommendations',
              'deals', 'talent_follow_ups')
    payload = {
        'at': int(time.time() * 1000), 'source': SOURCE,
        'classification': dict(classification), 'talent': dict(row),
        'related': {table: _rows(conn, table, talent_id) for table in tables},
    }
    directory = Path(audit_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{talent_id}-{payload["at"]}.json'
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + '\n',
                    encoding='utf-8')
    return path


def apply_to_talent(conn, talent_id, classification, audit_dir):
    """对单个候选执行排除；调用方负责 commit/rollback。任何保护条件不满足都不删。"""
    if not classification or classification.get('action') not in ('delete', 'archive'):
        raise ValueError('非法排除动作')
    conn.row_factory = sqlite3.Row
    row = conn.execute('SELECT * FROM talents WHERE id=?', (talent_id,)).fetchone()
    if not row:
        return {'id': talent_id, 'status': 'not_found'}
    if row['tier'] != 'prospect':
        return {'id': talent_id, 'status': 'protected', 'reason': '仅处理候选达人'}
    # 有合作/跟进事实时，不能把历史关系级联抹掉；转人工处理。
    for table in ('deals', 'talent_follow_ups'):
        if table in _tables(conn) and conn.execute(
                f'SELECT COUNT(*) FROM {table} WHERE talent_id=?', (talent_id,)).fetchone()[0]:
            return {'id': talent_id, 'status': 'protected', 'reason': f'存在 {table} 记录'}
    backup = _write_backup(conn, row, classification, audit_dir)
    now_ms = int(time.time() * 1000)
    if classification['action'] == 'delete':
        for table in ('product_talent_match', 'talent_field_marks',
                      'talent_field_history', 'talent_tier_history',
                      'talent_collects', 'talent_recommendations'):
            if table in _tables(conn):
                conn.execute(f'DELETE FROM {table} WHERE talent_id=?', (talent_id,))
        conn.execute('DELETE FROM talents WHERE id=? AND tier=?', (talent_id, 'prospect'))
        return {'id': talent_id, 'status': 'deleted', 'backup': str(backup),
                'code': classification['code']}
    reason = str(classification['reason'])
    old_note = str(row['contact_note'] or '').strip()
    note = f'{old_note}\n{reason}' if old_note else reason
    conn.execute(
        "UPDATE talents SET tier='archived', coop_status='不合作', contact_note=?, "
        'tier_changed_at=?, updated_at=? WHERE id=? AND tier=?',
        (note, str(now_ms), now_ms, talent_id, 'prospect'))
    conn.execute(
        'INSERT INTO talent_tier_history (talent_id,old_tier,new_tier,reason,source,changed_at) '
        'VALUES (?,?,?,?,?,?)',
        (talent_id, 'prospect', 'archived', reason, SOURCE, str(now_ms)))
    return {'id': talent_id, 'status': 'archived', 'backup': str(backup),
            'code': classification['code']}


def apply_by_douyin(db_path, douyin_id, classification, audit_dir):
    """采集写库前按已核验抖音号处理旧候选；新账号无行时自然只跳过。"""
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM talents WHERE douyin_id=? AND tier='prospect'", (douyin_id,))]
        results = [apply_to_talent(conn, tid, classification, audit_dir) for tid in ids]
        conn.commit()
        return results
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
