#!/usr/bin/env python3
"""P0-2 分层盲测：独立规则判分后，再揭示生产结论对拍。

只以只读模式打开数据库；不写业务数据。默认只打印 JSON，传入
--report-prefix 时才写 Markdown/CSV 报告。抽样使用固定 SHA-256 种子。
"""
import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from talent_verdict import attach_list_verdicts

FIELDS = ('category', 'followers', 'rating_score', 'total_shops')
PART_FIELD = {
    'category': 'category',
    'followers': 'followers',
    'rating': 'rating_score',
    'shops': 'total_shops',
}
COLORS = ('green', 'yellow', 'gray', 'red')
COLOR_CN = {'green': '绿', 'yellow': '黄', 'gray': '灰', 'red': '红'}


def connect_readonly(path):
    return sqlite3.connect(f'file:{Path(path).resolve()}?mode=ro', uri=True)


def rows_as_dicts(conn, sql, params=()):
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(sql, params)]


def load_marks(conn):
    result = {}
    for row in rows_as_dicts(conn, 'SELECT talent_id,field,tier,source,at FROM talent_field_marks'):
        result.setdefault(row['talent_id'], {})[row['field']] = row
    return result


def production_rows(conn):
    rows = rows_as_dicts(conn, "SELECT * FROM talents WHERE tier='prospect' ORDER BY id")
    return attach_list_verdicts(conn, rows)


def canonical_category(value):
    value = str(value or '').strip()
    return '鞋靴' if value in ('鞋靴箱包', '箱包', '鞋靴') else value


def split_categories(value):
    return {canonical_category(v) for v in re.split(r'[/，,]', str(value or '')) if v.strip()}


def distribution_categories(value):
    try:
        data = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()
    return {canonical_category(k) for k in data if str(k).strip()}


def independent_benchmark(conn):
    """按需求原文独立取基准，不复用生产 load_category_benchmark。"""
    rows = conn.execute(
        "SELECT category FROM products WHERE status='active' "
        "AND category IS NOT NULL AND TRIM(category)<>''"
    ).fetchall()
    categories = {canonical_category(re.split(r'[/，,]', str(r[0]), maxsplit=1)[0]) for r in rows}
    categories.discard('')
    if categories:
        return categories
    rows = conn.execute(
        "SELECT category_distribution FROM talents "
        "WHERE category_distribution IS NOT NULL AND TRIM(category_distribution)<>''"
    ).fetchall()
    categories = set()
    for row in rows:
        categories.update(distribution_categories(row[0]))
    return categories


def real(marks, field):
    return (marks.get(field) or {}).get('tier') == '实测'


def number(value):
    try:
        return float(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def has_value(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def independent_decision(talent, marks, benchmark):
    """独立判据：输入只有原始字段、实测标记和商品基准，不读生产结论。"""
    primary = split_categories(talent.get('category'))
    distribution = distribution_categories(talent.get('category_distribution'))
    if real(marks, 'category') and primary.intersection(benchmark):
        category = 40
    elif real(marks, 'category_distribution') and distribution.intersection(benchmark):
        category = 25
    else:
        category = 0

    followers = 0
    follower_count = number(talent.get('followers'))
    if real(marks, 'followers') and follower_count is not None:
        if 10000 <= follower_count <= 500000:
            followers = 25
        elif 5000 <= follower_count < 10000 or 500000 < follower_count <= 1000000:
            followers = 10

    rating = 0
    rating_value = number(talent.get('rating_score'))
    if real(marks, 'rating_score') and rating_value is not None:
        if rating_value >= 4.5:
            rating = 20
        elif 4.0 <= rating_value < 4.5:
            rating = 10

    shops = 0
    shop_count = number(talent.get('total_shops'))
    if real(marks, 'total_shops') and shop_count is not None:
        if shop_count >= 5:
            shops = 15
        elif shop_count >= 1:
            shops = 8

    parts = {'category': category, 'followers': followers, 'rating': rating, 'shops': shops}
    total = sum(parts.values())
    if total >= 65:
        color = 'green'
    elif total >= 45:
        color = 'yellow'
    elif total >= 25:
        color = 'gray'
    else:
        # 独立判据同样要求实测不匹配证据；零分但缺证据不是红。
        proven_mismatch = real(marks, 'category') and bool(primary) and category == 0
        color = 'red' if proven_mismatch else 'gray'
    gray_kind = ''
    if color == 'gray':
        category_ok = category > 0
        followers_ok = followers == 25
        gray_kind = ('only_followers' if category_ok and not followers_ok else
                     'only_category' if followers_ok and not category_ok else 'multiple')
    score_text = f'类目{category}+粉丝{followers}+评分{rating}+店铺{shops}={total}'
    return {'parts': parts, 'score': total, 'color': color,
            'gray_kind': gray_kind, 'score_text': score_text}


def choose_sample(rows, seed, per_color):
    selected = []
    for color in COLORS:
        group = [r for r in rows if (r.get('contact_verdict') or {}).get('key') == color]
        group.sort(key=lambda r: hashlib.sha256(f"{seed}:{r['id']}".encode()).hexdigest())
        selected.extend(group[:min(per_color, len(group))])
    return selected


def untrusted_dimensions(talent, marks):
    result = []
    category_has_real_evidence = real(marks, 'category') or real(marks, 'category_distribution')
    if not category_has_real_evidence:
        result.append('category')
    for field in ('followers', 'rating_score', 'total_shops'):
        if not real(marks, field):
            result.append(field)
    return result


def expected_gray_gaps(talent, marks, expected):
    if expected['color'] != 'gray':
        return []
    gaps = []
    if expected['parts']['category'] == 0:
        status = ('不匹配' if real(marks, 'category') else
                  '待核' if has_value(talent.get('category')) else '未采集')
        gaps.append(('category', status))
    if expected['parts']['followers'] != 25:
        status = ('不在区间' if real(marks, 'followers') else
                  '待核' if has_value(talent.get('followers')) else '未采集')
        gaps.append(('followers', status))
    return gaps


def compare_row(talent, marks, benchmark):
    expected = independent_decision(talent, marks, benchmark)
    actual = talent.get('contact_verdict') or {}
    mismatches = []
    if actual.get('score_parts') != expected['parts']:
        mismatches.append('score_parts')
    for key, expected_key in (('score', 'score'), ('key', 'color'),
                              ('gray_kind', 'gray_kind'), ('score_text', 'score_text')):
        if actual.get(key, '') != expected[expected_key]:
            mismatches.append(key)

    # 信息不足单独验收：未实测维度不得分；灰行必须准确列出类目/粉丝缺口。
    deficient = untrusted_dimensions(talent, marks)
    info_errors = []
    for field in deficient:
        part = next(k for k, v in PART_FIELD.items() if v == field)
        if (actual.get('score_parts') or {}).get(part) != 0:
            info_errors.append(f'{field}:untrusted_scored')
    expected_gaps = expected_gray_gaps(talent, marks, expected)
    if expected['color'] == 'gray':
        actual_gaps = [(g.get('field'), g.get('status')) for g in actual.get('gaps') or []]
        if actual_gaps != expected_gaps:
            info_errors.append('gray_gaps')
        if any(not (g.get('action') or '').strip() for g in actual.get('gaps') or []):
            info_errors.append('gray_action')
    return {
        'id': talent['id'],
        'name': talent.get('name') or '',
        'expected': expected,
        'actual': actual,
        'conclusion_ok': not mismatches,
        'mismatches': mismatches,
        'info_applicable': bool(deficient),
        'info_ok': not info_errors,
        'info_errors': info_errors,
        'deficient_fields': deficient,
        'mark_tiers': {f: (marks.get(f) or {}).get('tier', '空') for f in FIELDS},
        'evidence': {f: talent.get(f) for f in (*FIELDS, 'category_distribution')},
    }


def summarize(comparisons, all_rows, seed):
    info_rows = [r for r in comparisons if r['info_applicable']]
    conclusion_ok = sum(r['conclusion_ok'] for r in comparisons)
    info_ok = sum(r['info_ok'] for r in info_rows)
    return {
        'seed': seed,
        'population': len(all_rows),
        'distribution': dict(Counter(r['contact_verdict']['key'] for r in all_rows)),
        'sample': len(comparisons),
        'conclusion_correct': conclusion_ok,
        'conclusion_rate': round(conclusion_ok / len(comparisons), 4) if comparisons else 0,
        'info_rows': len(info_rows),
        'info_correct': info_ok,
        'info_rate': round(info_ok / len(info_rows), 4) if info_rows else 1,
        'passed': conclusion_ok == len(comparisons) and info_ok == len(info_rows),
    }


def write_reports(prefix, comparisons, summary):
    prefix = Path(prefix)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    with prefix.with_suffix('.csv').open('w', encoding='utf-8-sig', newline='') as f:
        fields = ['id', 'name', 'expected_color', 'actual_color', 'expected_score', 'actual_score',
                  'score_text', 'conclusion_ok', 'info_applicable', 'info_ok', 'deficient_fields',
                  'category', 'followers', 'rating_score', 'total_shops', 'mark_tiers', 'errors']
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        for row in comparisons:
            writer.writerow({
                'id': row['id'], 'name': row['name'],
                'expected_color': row['expected']['color'], 'actual_color': row['actual'].get('key'),
                'expected_score': row['expected']['score'], 'actual_score': row['actual'].get('score'),
                'score_text': row['expected']['score_text'], 'conclusion_ok': row['conclusion_ok'],
                'info_applicable': row['info_applicable'], 'info_ok': row['info_ok'],
                'deficient_fields': '|'.join(row['deficient_fields']),
                **{f: row['evidence'].get(f) for f in FIELDS},
                'mark_tiers': json.dumps(row['mark_tiers'], ensure_ascii=False),
                'errors': '|'.join(row['mismatches'] + row['info_errors']),
            })
    lines = [
        '# P0-2 分层盲测验收', '',
        f"- 总体：{summary['population']} 位候选达人；固定种子：`{summary['seed']}`。",
        '- 方法：按生产颜色分层抽样；独立规则实现只看原始字段、实测标记和商品基准，判完后才对拍生产结论。',
        '- 指标分离：规则一致率核对分项、总分、颜色、灰层类型和分数文案；信息不足识别率只统计存在未实测维度的样本。规则一致不等于商务真值正确。',
        f"- 分层样本：{summary['sample']} 行；规则一致 {summary['conclusion_correct']}/{summary['sample']}"
        f"（{summary['conclusion_rate']:.1%}）；信息不足 {summary['info_correct']}/{summary['info_rows']}"
        f"（{summary['info_rate']:.1%}）。",
        f"- 总体分布：绿 {summary['distribution'].get('green', 0)} / 黄 {summary['distribution'].get('yellow', 0)}"
        f" / 灰 {summary['distribution'].get('gray', 0)} / 红 {summary['distribution'].get('red', 0)}。", '',
        '| 达人 | 盲判 | 生产 | 分数构成 | 规则一致 | 信息不足 |', '|---|---|---|---|---|---|',
    ]
    for row in comparisons:
        info = '不适用' if not row['info_applicable'] else '✅' if row['info_ok'] else '❌ ' + '|'.join(row['info_errors'])
        conclusion = '✅' if row['conclusion_ok'] else '❌ ' + '|'.join(row['mismatches'])
        lines.append(
            f"| {row['name']} | {COLOR_CN[row['expected']['color']]} {row['expected']['score']} | "
            f"{COLOR_CN.get(row['actual'].get('key'), '?')} {row['actual'].get('score')} | "
            f"`{row['expected']['score_text']}` | {conclusion} | {info} |"
        )
    lines += ['', '明细：同前缀 CSV。脚本默认只读数据库，不写业务数据。', '']
    prefix.with_suffix('.md').write_text('\n'.join(lines), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', default=str(ROOT / 'data/solobrave.db'))
    parser.add_argument('--seed', default='p0-2-v5-20261207')
    parser.add_argument('--per-color', type=int, default=6)
    parser.add_argument('--report-prefix', help='可选：写入 <prefix>.md 和 <prefix>.csv')
    args = parser.parse_args()
    conn = connect_readonly(args.db)
    try:
        rows = production_rows(conn)
        marks = load_marks(conn)
        benchmark = independent_benchmark(conn)
        sample = choose_sample(rows, args.seed, args.per_color)
        comparisons = [compare_row(r, marks.get(r['id'], {}), benchmark) for r in sample]
        summary = summarize(comparisons, rows, args.seed)
        if args.report_prefix:
            write_reports(args.report_prefix, comparisons, summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if not summary['passed']:
            for row in comparisons:
                if not row['conclusion_ok'] or not row['info_ok']:
                    print(json.dumps({'id': row['id'], 'name': row['name'],
                                      'errors': row['mismatches'] + row['info_errors']}, ensure_ascii=False))
            raise SystemExit(1)
    finally:
        conn.close()


if __name__ == '__main__':
    main()
