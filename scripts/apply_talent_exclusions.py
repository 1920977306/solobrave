#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 2026-12-09 新口径清理候选达人。默认 dry-run；--apply 才写库。

无数据/无商品只认实测 0；库内未采集绝不推断为平台无数据。公司名直接删除，
店铺 1–4 家归档不合作。每次 apply 先备份整库和每个对象的关联记录。
"""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import talent_exclusion as ex


def candidates(conn):
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM talents WHERE tier='prospect'")]
    out = []
    for row in rows:
        marks = {r['field']: r for r in conn.execute(
            "SELECT field,tier,source,at FROM talent_field_marks WHERE talent_id=? AND tier='实测'",
            (row['id'],))}
        rule = ex.classify({'name': row.get('name')})
        evidence = '公司/店名形态'
        if not rule:
            product_field = next((f for f in ('total_products', 'product_count')
                                  if f in marks), None)
            if product_field:
                value = ex._number(row.get(product_field))
                other_field = 'product_count' if product_field == 'total_products' else 'total_products'
                other = ex._number(row.get(other_field))
                if value == 0 and not (other is not None and other > 0):
                    rule = {'action': 'delete', 'code': 'no_products',
                            'reason': '带货商品数实测为 0，删除并跳过'}
                    evidence = f'{product_field} 实测 0（{marks[product_field]["source"]}）'
        if not rule and 'total_shops' in marks:
            shops = ex._number(row.get('total_shops'))
            if shops is not None and 1 <= shops <= 4:
                rule = {'action': 'archive', 'code': 'few_shops',
                        'reason': f'合作店铺实测 {int(shops)} 家（1–4 家），不合作'}
                evidence = f'total_shops 实测 {int(shops)}（{marks["total_shops"]["source"]}）'
        if rule:
            out.append({'id': row['id'], 'name': row['name'],
                        'douyin_id': row.get('douyin_id'), 'evidence': evidence,
                        'classification': rule})
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--db', default='/Users/qichen/solobrave-prod/data/solobrave.db')
    parser.add_argument('--audit-dir', required=bool(__import__('sys').argv[1:2] == ['--apply']))
    parser.add_argument('--report', default='')
    args = parser.parse_args()
    if args.apply and not args.audit_dir:
        parser.error('--apply 必须提供 --audit-dir')
    db_path = Path(args.db)
    audit_dir = Path(args.audit_dir) if args.audit_dir else None
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        items = candidates(conn)
        result = {'at': int(time.time() * 1000), 'dry_run': not args.apply,
                  'db': str(db_path), 'matched': len(items), 'items': items,
                  'results': []}
        if args.apply:
            audit_dir.mkdir(parents=True, exist_ok=True)
            backup_path = audit_dir / f'solobrave-before-exclusions-{result["at"]}.db'
            backup_conn = sqlite3.connect(str(backup_path))
            try:
                conn.backup(backup_conn)
            finally:
                backup_conn.close()
            result['full_db_backup'] = str(backup_path)
            for item in items:
                result['results'].append(ex.apply_to_talent(
                    conn, item['id'], item['classification'], audit_dir))
            conn.commit()
        if args.report:
            Path(args.report).write_text(json.dumps(
                result, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    main()
