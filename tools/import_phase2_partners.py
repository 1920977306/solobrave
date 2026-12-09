"""二期合作达人批量建档管道（2026-12-09 老大拍板，partner 口径修订版）

两套标准两个池（老大拍板②）：
- **partner 池（合作过的人）**：准入凭「合作事实」——GMV>0 / 有订单记录 / 有结算，
  直接 tier=partner 进池，**不判 A/B/C**，不看商品数/店铺数（五条是给陌生人的）。
- **prospect 池（名单里无成交证据的）**：按五条标准判 A/B/C，一个不能少。

能力：读 CSV/Excel → 按抖音号去重 → 自动建档 → 分池判定。
幂等：同一份名单导两次，第二次只更新不新建（唯一键 = 抖音号）。
冲突：抖音号已存在 → 只更新合作字段（GMV/结算/合作时间/联系方式），不动采集字段；
      有成交证据 → 同时升 tier=partner；
      昵称撞但抖音号不同 → 两条都建，双方标「疑似同人」标签，进人工复核（报告列出）。
预览：默认 --dry-run 只出报告（新建/更新/冲突/文件内重复/逐行判定），--apply 才落库。

用法：
  python3 tools/import_phase2_partners.py 名单.csv              # 预览
  python3 tools/import_phase2_partners.py 名单.xlsx --apply     # 落库
"""
import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import talent_gates as tg  # noqa: E402

try:
    import field_marks as _fm
except Exception:  # field_marks 在仓库根
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import field_marks as _fm  # noqa: E402

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'data', 'solobrave.db')

# 表头别名 → 内部字段（小写去空格匹配）
HEADER_ALIASES = {
    '抖音号': 'douyin_id', 'douyin_id': 'douyin_id', 'douyinid': 'douyin_id', '抖音id': 'douyin_id',
    '昵称': 'name', '达人昵称': 'name', 'name': 'name',
    '粉丝': 'followers', '粉丝数': 'followers', 'followers': 'followers',
    '类目': 'category', '主营类目': 'category', 'category': 'category',
    'gmv': 'coop_gmv', '合作gmv': 'coop_gmv', '成交额': 'coop_gmv',
    '结算金额': 'coop_settle', '结算': 'coop_settle', '月结算': 'monthly_settlement',
    '合作时间': 'coop_date', '首次合作': 'coop_date', '合作日期': 'coop_date',
    '微信': 'contact_wechat', '联系方式': 'contact_wechat', '微信号': 'contact_wechat',
    '电话': 'contact_phone', '手机号': 'contact_phone',
    '佣金': 'commission_requirement', '佣金要求': 'commission_requirement',
    '备注': 'remark', '合作状态': 'coop_status_label',
    '订单数': 'coop_order_count', '订单': 'coop_order_count',
    '成交订单数': 'coop_order_count', '订单量': 'coop_order_count',
}
COOP_FIELDS = ('coop_gmv', 'coop_settle', 'monthly_settlement', 'contact_wechat',
               'contact_phone', 'commission_requirement', 'first_coop_at', 'last_coop_at',
               'coop_status_label', 'remark', 'coop_order_count')


def _has_deal_evidence(coop):
    """partner 池准入凭「合作事实」（老大 12-09 拍板②）：有成交/订单/结算证据即 partner，
    不套五条标准（五条是给广场陌生人的）。商品数/店铺数不参与 partner 准入。"""
    for k in ('coop_gmv', 'coop_order_count', 'coop_settle'):
        v = coop.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return True
    return False


def _norm_header(h):
    return re.sub(r'[\s　]', '', str(h or '')).lower()


def _norm_douyin(v):
    s = str(v or '').strip().lstrip('@')
    return s


def _num(v):
    try:
        if v is None or v == '':
            return None
        return float(str(v).replace(',', '').replace('¥', '').replace('元', '').strip())
    except (TypeError, ValueError):
        return None


def _parse_date_ms(v):
    """合作时间 → 毫秒时间戳。支持 2026-01-01 / 2026/01/01 / 20260101 / 时间戳。"""
    s = str(v or '').strip()
    if not s:
        return None
    n = _num(s)
    if n is not None and n > 1e12:
        return int(n)
    m = re.search(r'(20\d{2})[-/年.]?(\d{1,2})[-/月.]?(\d{1,2})', s)
    if m:
        try:
            import datetime as dt
            d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return int(d.timestamp() * 1000)
        except (ValueError, OverflowError):
            return None
    return None


def load_rows(path):
    """CSV / XLSX → [{field: value}]（按 HEADER_ALIASES 映射，未识别列忽略）。"""
    ext = os.path.splitext(path)[1].lower()
    raw_rows = []
    headers = []
    if ext in ('.xlsx', '.xlsm'):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                headers = list(row)
            else:
                raw_rows.append(list(row))
        wb.close()
    else:
        with open(path, newline='', encoding='utf-8-sig') as f:
            reader = csv.reader(f)
            for i, row in enumerate(reader):
                if i == 0:
                    headers = row
                else:
                    raw_rows.append(row)
    mapping = {}
    for idx, h in enumerate(headers):
        key = HEADER_ALIASES.get(_norm_header(h))
        if key and key not in mapping.values():
            mapping[idx] = key
    rows = []
    for raw in raw_rows:
        rec = {}
        for idx, key in mapping.items():
            if idx < len(raw) and raw[idx] not in (None, ''):
                rec[key] = raw[idx]
        if rec.get('douyin_id') or rec.get('name'):
            rows.append(rec)
    return rows


def plan_import(conn, rows, source_name):
    """逐行定计划。返回 (plan, stats)。plan: [{action, ...}]"""
    now = int(time.time() * 1000)
    seen = {}
    plan, stats = [], {'new': 0, 'update': 0, 'name_clash': 0, 'file_dup': 0, 'skipped': 0}
    for i, rec in enumerate(rows):
        did = _norm_douyin(rec.get('douyin_id'))
        name = str(rec.get('name') or '').strip()
        if not did:
            stats['skipped'] += 1
            plan.append({'row': i + 2, 'action': 'skip', 'reason': '缺抖音号（唯一键，无法建档）', 'name': name})
            continue
        if did in seen:
            stats['file_dup'] += 1
            plan.append({'row': i + 2, 'action': 'file_dup', 'name': name, 'douyin_id': did,
                         'reason': f'文件内重复，沿用第 {seen[did]} 行'})
            continue
        seen[did] = i + 2
        existing = conn.execute('SELECT id, name, status, COALESCE(tier, \'prospect\') AS tier '
                                'FROM talents WHERE douyin_id = ?', (did,)).fetchone()
        # 归一数值/日期
        coop = {}
        for k in ('coop_gmv', 'coop_settle', 'monthly_settlement'):
            v = _num(rec.get(k))
            if v is not None:
                coop[k] = v
        v = _num(rec.get('coop_order_count'))
        if v is not None:
            coop['coop_order_count'] = int(v)
        dms = _parse_date_ms(rec.get('coop_date'))
        if dms:
            coop['first_coop_at'] = dms
            coop['last_coop_at'] = dms
        for k in ('contact_wechat', 'contact_phone', 'commission_requirement', 'remark'):
            if rec.get(k):
                coop[k] = str(rec[k]).strip()
        if rec.get('coop_status_label'):
            coop['coop_status_label'] = str(rec['coop_status_label']).strip()
        evidence = _has_deal_evidence(coop)

        fields_for_marks = []
        gate_row = {'name': name, 'douyin_id': did}
        if existing is None:
            # 新建：全字段带上（采集字段缺失不造假，交 classify 判 C）
            new_row = dict(gate_row)
            if rec.get('category'):
                new_row['category'] = str(rec['category']).strip()
            fo = _num(rec.get('followers'))
            if fo is not None:
                new_row['followers'] = fo
            new_row.update(coop)
            clash = conn.execute('SELECT id FROM talents WHERE name = ? AND douyin_id != ?',
                                 (name, did)).fetchone() if name else None
            if evidence:
                # partner 池（老大拍板②）：凭合作事实直接进，不判 A/B/C
                action = 'new_partner_name_clash' if clash else 'new_partner'
                stats['new'] += 1
                if clash:
                    stats['name_clash'] += 1
                plan.append({'row': i + 2, 'action': action, 'name': name, 'douyin_id': did,
                             'coop': coop, 'followers': new_row.get('followers'),
                             'category': new_row.get('category')})
            else:
                cls, fails, missing, _ = tg.classify(new_row, now)
                action = 'new_name_clash' if clash else 'new'
                if clash:
                    stats['name_clash'] += 1
                stats['new'] += 1
                plan.append({'row': i + 2, 'action': action, 'name': name, 'douyin_id': did,
                             'class': cls, 'fails': fails, 'missing': missing, 'coop': coop,
                             'followers': new_row.get('followers'), 'category': new_row.get('category')})
        else:
            # 更新：只动合作字段，绝不碰采集字段（粉丝/类目/商品/店铺）；有成交证据升 partner
            stats['update'] += 1
            plan.append({'row': i + 2, 'action': 'update', 'name': name, 'douyin_id': did,
                         'talent_id': existing['id'], 'existing_name': existing['name'],
                         'existing_status': existing['status'], 'existing_tier': existing['tier'],
                         'coop': coop, 'promote_partner': evidence})
    return plan, stats


def apply_import(conn, plan, source_name, dry_run=True):
    now = int(time.time() * 1000)
    applied = {'created': [], 'updated': [], 'tagged': []}
    for p in plan:
        if p['action'] in ('new_partner', 'new_partner_name_clash'):
            # partner 池：凭合作事实准入，不判 A/B/C，直接 active 进池
            tid = f"tal_p2_{now}_{os.urandom(3).hex()}"
            tags = ['二期合作']
            if p['action'] == 'new_partner_name_clash':
                tags.append('疑似同人')
            cols = {'id': tid, 'name': p['name'], 'douyin_id': p['douyin_id'],
                    'tier': 'partner', 'status': 'active', 'created_by': 'phase2_import',
                    'cooperation_status': 'cooperating',
                    'created_at': now, 'updated_at': now,
                    'tags': json.dumps(tags, ensure_ascii=False)}
            if p.get('category'):
                cols['category'] = p['category']
            if p.get('followers') is not None:
                cols['followers'] = p['followers']
            for k, v in (p.get('coop') or {}).items():
                if k == 'coop_status_label':
                    continue
                cols[k] = v
            keys = list(cols.keys())
            conn.execute(f"INSERT INTO talents ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                         [cols[k] for k in keys])
            marks = []
            if p.get('followers') is not None:
                marks.append('followers')
            if p.get('category'):
                marks.extend(['category', 'main_category'])
            marks.extend([k for k in ('coop_gmv', 'coop_settle', 'monthly_settlement',
                                      'coop_order_count') if k in cols])
            if marks:
                _fm.write_marks(conn, tid, marks, '实测', f'phase2_import:{source_name}', now)
            applied['created'].append((p['name'], tid, 'partner池'))
            if p['action'] == 'new_partner_name_clash':
                applied['tagged'].append((p['name'], tid, '疑似同人'))
        elif p['action'] in ('new', 'new_name_clash'):
            tid = f"tal_p2_{now}_{os.urandom(3).hex()}"
            tags = ['二期合作']
            if p['action'] == 'new_name_clash':
                tags.append('疑似同人')
            cls = p['class']
            status = tg.STATUS_BY_CLASS.get(cls, 'pending_verify')
            cols = {'id': tid, 'name': p['name'], 'douyin_id': p['douyin_id'],
                    'tier': 'prospect', 'status': status, 'created_by': 'phase2_import',
                    'cooperation_status': 'cooperating',
                    'created_at': now, 'updated_at': now,
                    'tags': json.dumps(tags, ensure_ascii=False)}
            if p.get('category'):
                cols['category'] = p['category']
            if p.get('followers') is not None:
                cols['followers'] = p['followers']
            for k, v in (p.get('coop') or {}).items():
                if k == 'coop_status_label':
                    continue
                cols[k] = v
            keys = list(cols.keys())
            conn.execute(f"INSERT INTO talents ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                         [cols[k] for k in keys])
            # field_marks：名单带入的字段标 实测（来源=文件名），五条判类口径可复核
            marks = []
            if p.get('followers') is not None:
                marks.append('followers')
            if p.get('category'):
                marks.extend(['category', 'main_category'])
            marks.extend([k for k in ('coop_gmv', 'coop_settle', 'monthly_settlement',
                                      'coop_order_count')
                          if k in cols])
            if marks:
                _fm.write_marks(conn, tid, marks, '实测', f'phase2_import:{source_name}', now)
            applied['created'].append((p['name'], tid, cls))
            if p['action'] == 'new_name_clash':
                applied['tagged'].append((p['name'], tid, '疑似同人'))
        elif p['action'] == 'update':
            sets, vals = [], []
            for k, v in (p.get('coop') or {}).items():
                if k == 'coop_status_label':
                    continue
                sets.append(f'{k} = ?')
                vals.append(v)
            if p.get('promote_partner'):
                sets.append("tier = 'partner'")
            if sets:
                sets.append('updated_at = ?')
                vals.append(now)
                vals.append(p['talent_id'])
                conn.execute(f"UPDATE talents SET {','.join(sets)} WHERE id = ?", vals)
                marks = [k for k in ('coop_gmv', 'coop_settle', 'monthly_settlement',
                                     'coop_order_count') if k in (p.get('coop') or {})]
                if marks:
                    _fm.write_marks(conn, p['talent_id'], marks, '实测',
                                    f'phase2_import:{source_name}', now)
                applied['updated'].append((p['name'], p['talent_id']))
    return applied


def print_report(plan, stats, applied=None):
    print(f"== 二期名单导入{'预览' if applied is None else '执行'}报告 ==")
    print(f"新建 {stats['new']} / 更新 {stats['update']} / 昵称撞 {stats['name_clash']} "
          f"/ 文件内重复 {stats['file_dup']} / 缺键跳过 {stats['skipped']}")
    for p in plan:
        if p['action'] == 'skip':
            print(f"  [跳过] 行{p['row']} {p.get('name', '')}: {p['reason']}")
        elif p['action'] == 'file_dup':
            print(f"  [文件内重复] 行{p['row']} {p['name']} (@{p['douyin_id']}): {p['reason']}")
        elif p['action'] in ('new_partner', 'new_partner_name_clash'):
            tag = ' ⚠️昵称撞→疑似同人' if p['action'] == 'new_partner_name_clash' else ''
            print(f"  [新建→partner池]{tag} {p['name']} @{p['douyin_id']}"
                  f"（粉{p.get('followers') or '—'}/{p.get('category') or '—'}，凭成交证据准入，不判A/B/C）")
        elif p['action'] in ('new', 'new_name_clash'):
            tag = ' ⚠️昵称撞→疑似同人' if p['action'] == 'new_name_clash' else ''
            fails = ('；不达标: ' + '、'.join(p['fails'])) if p['fails'] else ''
            print(f"  [新建→{p['class']}(prospect)]{tag} {p['name']} @{p['douyin_id']}"
                  f"（粉{p.get('followers') or '—'}/{p.get('category') or '—'}）{fails}")
        elif p['action'] == 'update':
            coop = '、'.join(f'{k}={v}' for k, v in (p.get('coop') or {}).items()) or '（无合作字段值）'
            promo = '；有成交证据→升partner' if p.get('promote_partner') else ''
            print(f"  [更新] {p['name']} @{p['douyin_id']} → 已存在 {p['talent_id']}"
                  f"（{p['existing_name']}/{p['existing_status'] or 'active'}）只动合作字段: {coop}{promo}")
    if applied is not None:
        print(f"-- 已建 {len(applied['created'])} / 已更新 {len(applied['updated'])} --")
        for n, tid, cls in applied['created']:
            print(f"  + {n} [{tid}] → {cls}")
        for n, tid in applied['updated']:
            print(f"  ~ {n} [{tid}]")
        for n, tid, tag in applied['tagged']:
            print(f"  ⚠ {n} [{tid}] 标「{tag}」，待人工复核")


def main():
    ap = argparse.ArgumentParser(description='二期合作达人批量建档管道')
    ap.add_argument('file', help='名单 CSV/XLSX（必填列: 抖音号、昵称）')
    ap.add_argument('--apply', action='store_true', help='落库（默认只预览）')
    args = ap.parse_args()

    rows = load_rows(args.file)
    if not rows:
        print('名单为空或表头未识别（需要「抖音号」「昵称」列）')
        sys.exit(1)
    source_name = os.path.basename(args.file)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    _fm.ensure_marks_schema(conn)
    try:
        plan, stats = plan_import(conn, rows, source_name)
        print_report(plan, stats)
        if not args.apply:
            print('\n[dry-run] 以上为预览，确认无误后加 --apply 落库。')
            return
        applied = apply_import(conn, plan, source_name)
        conn.commit()
        print_report(plan, stats, applied)
        # 幂等自证：同一份名单再跑一遍 plan，新建应为 0
        plan2, stats2 = plan_import(conn, rows, source_name)
        print(f"\n[幂等自证] 同名单复跑预览: 新建 {stats2['new']}（应为 0，全部转更新）"
              f" / 更新 {stats2['update']}")
    finally:
        conn.close()


if __name__ == '__main__':
    main()
