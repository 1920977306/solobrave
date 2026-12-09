#!/usr/bin/env python3
"""达人库分层 sweep（2026-12-09，老大拍板）：宽口径重算 A/B/C 并按结果转 status。

用法：
  python3 tools/talent_gating_sweep.py            # dry-run，只出报告
  python3 tools/talent_gating_sweep.py --apply    # 执行分层（先自动备份）

口径单一真源在 tools/talent_gates.py（与 POST 准入闸共用）。
转态规则：A→active（留候选池） / B→archived（留档不删） / C→pending_verify（待核实，不进池）。
幂等：重跑 converge；只动 active/pending_verify 行（archived/demo 不追诉、不复活）。
status 列写入走显式白名单 UPDATE，不碰其余列（复活竞态修法1同口径）。
"""
import argparse
import os
import shutil
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import talent_gates as tg

PROD = os.environ.get('SB_PROD_DIR', '/Users/qichen/solobrave-prod')
DB = os.path.join(PROD, 'data', 'solobrave.db')

# 显式转态白名单（谁可以被本 sweep 改状态）
SWEEPABLE = ('active', 'pending_verify')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='执行转态（默认 dry-run）')
    args = ap.parse_args()

    now_ms = int(time.time() * 1000)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM talents WHERE COALESCE(status,'active') IN ('active','pending_verify')"
    ).fetchall()

    plan = {'A': [], 'B': [], 'C': []}
    class_size = {'A': 0, 'B': 0, 'C': 0}
    unchanged = 0
    for r in rows:
        d = dict(r)
        cls, fails, missing, _detail = tg.classify(d, now_ms)
        class_size[cls] += 1
        cur = d.get('status') or 'active'
        target = tg.STATUS_BY_CLASS[cls]
        entry = {'id': d['id'], 'name': d['name'], 'douyin_id': d.get('douyin_id') or '',
                 'fails': fails, 'missing': missing, 'cur': cur, 'target': target}
        if cur == target:
            unchanged += 1
            continue
        plan[cls].append(entry)

    print(f"扫描 {len(rows)} 行（active+pending_verify；archived/demo 不追诉）")
    for cls in ('A', 'B', 'C'):
        moves = plan[cls]
        print(f"  {cls} 类共 {class_size[cls]} 人 → 其中需转{tg.STATUS_BY_CLASS[cls]}: {len(moves)} 人")
        for e in moves:
            why = '; '.join(e['fails']) if e['fails'] else '缺 ' + ','.join(e['missing'])
            print(f"    {e['name']} | {e['douyin_id']} | {why}")
    print(f"  无需变动: {unchanged}")

    if not args.apply:
        print("\n[dry-run] 未动库。确认名单后加 --apply。")
        conn.close()
        return
    if not (plan['A'] or plan['B'] or plan['C']):
        print("\n[apply] 无待转态行，收工。")
        conn.close()
        return

    bak = DB + f'.gating-bak-{time.strftime("%Y%m%d-%H%M%S")}'
    shutil.copy2(DB, bak)
    print(f"\n[apply] 备份 → {bak}")
    n = 0
    for cls in ('A', 'B', 'C'):
        for e in plan[cls]:
            conn.execute("UPDATE talents SET status=? WHERE id=? AND COALESCE(status,'active') IN ('active','pending_verify')",
                         (e['target'], e['id']))
            n += 1
    conn.commit()
    dist = dict(conn.execute("SELECT COALESCE(status,'NULL'), COUNT(*) FROM talents GROUP BY 1").fetchall())
    conn.close()
    print(f"[apply] 转态 {n} 行完成。status 分布: {dist}")


if __name__ == '__main__':
    main()
