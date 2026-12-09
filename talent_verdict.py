# -*- coding: utf-8 -*-
"""P0-2 达人库列表结论：商品类目基准 + 100 分制 + 灰层分档。"""
import json
import re
import sqlite3


RULE_VERSION = 'p0-2-v5-evidence-red'
CATEGORY_ALIASES = {'鞋靴箱包': '鞋靴', '箱包': '鞋靴', '鞋靴': '鞋靴'}


def _present(value, field):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if field == 'followers':
        try:
            return float(value) > 0
        except (TypeError, ValueError):
            return False
    return True


def _is_real(marks, field):
    mark = marks.get(field) or {}
    return mark.get('tier') == '实测'


def _canonical_category(value):
    value = str(value or '').strip()
    return CATEGORY_ALIASES.get(value, value)


def _category_parts(value):
    return {
        _canonical_category(part)
        for part in re.split(r'[/，,]', str(value or ''))
        if part.strip()
    }


def _distribution_categories(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return set()
    if not isinstance(value, dict):
        return set()
    return {_canonical_category(key) for key in value if str(key).strip()}


def load_category_benchmark(conn):
    """在推商品一级类目去重；商品类目全空/不可用时回退达人库类目分布。"""
    categories = set()
    try:
        rows = conn.execute(
            "SELECT DISTINCT category FROM products "
            "WHERE status='active' AND category IS NOT NULL AND TRIM(category)<>''"
        ).fetchall()
        # 基准来源①：当前在推商品 products.status=active 的 category 一级目录。
        for row in rows:
            root = re.split(r'[/，,]', str(row[0] or ''), maxsplit=1)[0]
            root = _canonical_category(root)
            if root:
                categories.add(root)
    except sqlite3.Error:
        categories = set()
    if categories:
        return {'source': 'products.active.category', 'categories': categories}

    # 基准来源②：商品表无可用类目时，才参考达人库 category_distribution 的键。
    try:
        rows = conn.execute(
            "SELECT DISTINCT category_distribution FROM talents "
            "WHERE category_distribution IS NOT NULL AND TRIM(category_distribution)<>''"
        ).fetchall()
        for row in rows:
            categories.update(_distribution_categories(row[0]))
    except sqlite3.Error:
        categories = set()
    return {'source': 'talents.category_distribution', 'categories': categories}


def _category_score(talent, marks, benchmark):
    categories = benchmark['categories']
    primary = _category_parts(talent.get('category'))
    if _is_real(marks, 'category') and primary & categories:
        return 40
    # 相关类目不凭主观行业映射：主营未完全匹配时，必须由实测类目分布佐证。
    if _is_real(marks, 'category_distribution'):
        distribution = _distribution_categories(talent.get('category_distribution'))
        if distribution & categories:
            return 25
    return 0


def _followers_number(value):
    try:
        return float(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _followers_score(talent, marks):
    if not _is_real(marks, 'followers'):
        return 0
    n = _followers_number(talent.get('followers'))
    if n is None:
        return 0
    if 10000 <= n <= 500000:
        return 25
    if 5000 <= n < 10000 or 500000 < n <= 1000000:
        return 10
    return 0


def _rating_score(talent, marks):
    if not _is_real(marks, 'rating_score'):
        return 0
    try:
        rating = float(talent.get('rating_score'))
    except (TypeError, ValueError):
        return 0
    if rating >= 4.5:
        return 20
    if 4.0 <= rating < 4.5:
        return 10
    return 0


def _shops_score(talent, marks):
    if not _is_real(marks, 'total_shops'):
        return 0
    try:
        shops = float(talent.get('total_shops'))
    except (TypeError, ValueError):
        return 0
    if shops >= 5:
        return 15
    if shops >= 3:
        return 8
    return 0


def _fmt_followers(value):
    n = _followers_number(value)
    if n is None:
        return '未知'
    if n >= 10000:
        return (f'{n / 10000:.1f}'.replace('.0', '') + ' 万')
    return f'{int(n):,}'


def _score_text(parts):
    return '类目{category}+粉丝{followers}+评分{rating}+店铺{shops}={total}'.format(
        total=sum(parts.values()), **parts)


def _result(key, label, emoji, summary, score_parts, gaps=None, gray_kind=''):
    gaps = gaps or []
    return {
        'key': key,
        'label': label,
        'emoji': emoji,
        'summary': summary,
        'score': sum(score_parts.values()),
        'score_parts': score_parts,
        'score_text': _score_text(score_parts),
        'gaps': gaps,
        'action': '；'.join(g['action'] for g in gaps),
        'gray_kind': gray_kind,
        'rule_version': RULE_VERSION,
    }


def _category_gap(talent, marks):
    if not _is_real(marks, 'category'):
        status = '待核' if _present(talent.get('category'), 'category') else '未采集'
        action = '重新采集百应类目并人工核对'
    else:
        status = '不匹配'
        action = '结合当前在推商品类目人工复核'
    return {'field': 'category', 'label': '类目', 'status': status, 'action': action}


def _followers_gap(talent, marks):
    if not _is_real(marks, 'followers'):
        status = '待核' if _present(talent.get('followers'), 'followers') else '未采集'
        action = '重新采集主页或百应粉丝数'
    else:
        status = '不在区间'
        action = '粉丝量级不在 1–50 万，由商务复核'
    return {'field': 'followers', 'label': '粉丝数', 'status': status, 'action': action}


def decide(talent, marks=None, category_benchmark=None):
    """100 分制；只有实测值得分，联系方式不参与。灰层按类目/粉丝缺口细分。"""
    marks = marks or {}
    # 直接单测/旧调用方的兼容基准；生产列表由 attach_list_verdicts 每批读取商品表。
    benchmark = category_benchmark or {
        'source': 'compatibility.shoes', 'categories': {'鞋靴'}}
    score_parts = {
        'category': _category_score(talent, marks, benchmark),
        'followers': _followers_score(talent, marks),
        'rating': _rating_score(talent, marks),
        'shops': _shops_score(talent, marks),
    }
    score = sum(score_parts.values())
    if score >= 65:
        return _result('green', '值得联系', '🟢', '综合匹配度达到联系标准', score_parts)
    if score >= 45:
        return _result('yellow', '再看看', '🟡', '综合匹配度中等，需商务复核', score_parts)
    if score < 25:
        # 红 = 低分 + 实测类目不匹配；无实测证据的低分只能进入灰层。
        primary = _category_parts(talent.get('category'))
        proven_mismatch = (
            _is_real(marks, 'category') and bool(primary) and score_parts['category'] == 0)
        if proven_mismatch:
            return _result('red', '别碰', '🔴', '实测类目不匹配，且综合匹配度低于 25 分',
                           score_parts)

    category_ok = score_parts['category'] > 0
    followers_ok = score_parts['followers'] == 25
    gaps = []
    if not category_ok:
        gaps.append(_category_gap(talent, marks))
    if not followers_ok:
        gaps.append(_followers_gap(talent, marks))
    if category_ok and not followers_ok:
        return _result('gray', '只缺粉丝', '⚪', '粉丝待补，类目已匹配',
                       score_parts, gaps, 'only_followers')
    if followers_ok and not category_ok:
        return _result('gray', '只缺类目', '⚪', '类目待补，粉丝已达标',
                       score_parts, gaps, 'only_category')
    return _result('gray', '两个都缺', '⚪', '类目和粉丝都待补',
                   score_parts, gaps, 'multiple')


def read_marks_for(conn, talent_ids):
    """批量读标记，避免列表逐行查库。"""
    ids = list(dict.fromkeys(t for t in talent_ids if t))
    marks = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        if not chunk:
            continue
        placeholders = ','.join('?' for _ in chunk)
        rows = conn.execute(
            'SELECT talent_id,field,tier,source,at FROM talent_field_marks '
            f'WHERE talent_id IN ({placeholders})', chunk).fetchall()
        for row in rows:
            marks.setdefault(row['talent_id'], {})[row['field']] = {
                'tier': row['tier'], 'source': row['source'], 'at': row['at']}
    return marks


def attach_list_verdicts(conn, talents):
    """原地附加 contact_verdict（字段名仅为兼容）；不改任何业务字段或库值。"""
    all_marks = read_marks_for(conn, [t.get('id') for t in talents])
    benchmark = load_category_benchmark(conn)
    for talent in talents:
        talent['contact_verdict'] = decide(
            talent, all_marks.get(talent.get('id'), {}), benchmark)
    return talents
