# -*- coding: utf-8 -*-
"""P0-2 达人库列表结论：只用实测字段，灰行必须给出缺口与补法。"""
import re


RULE_VERSION = 'p0-2-v1-real-only'
TARGET_CATEGORY = '鞋靴箱包'
TARGET_CATEGORY_PARTS = {'鞋靴箱包', '鞋靴', '箱包'}
CONTACT_FIELDS = ('contact_wechat', 'wechat', 'contact_phone', 'phone', 'contact')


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


def _gap(talent, marks, field, label, action):
    value = talent.get(field)
    status = '待核' if _present(value, field) else '未采集'
    return {'field': field, 'label': label, 'status': status, 'action': action}


def _category_gap(talent, marks):
    return _gap(talent, marks, 'category', '类目', '重新采集百应类目并人工核对')


def _followers_gap(talent, marks):
    return _gap(talent, marks, 'followers', '粉丝数', '重新采集主页或百应粉丝数')


def _contact_state(talent, marks):
    for field in CONTACT_FIELDS:
        if _present(talent.get(field), field) and _is_real(marks, field):
            return True
    return False


def _contact_gap(talent, marks):
    has_value = any(_present(talent.get(field), field) for field in CONTACT_FIELDS)
    return {
        'field': 'contact', 'label': '联系方式',
        'status': '待核' if has_value else '未采集',
        'action': '查看抖音主页或私信，补录并核验微信或电话',
    }


def _category_matches(value):
    parts = [p.strip() for p in re.split(r'[/，,]', str(value or '')) if p.strip()]
    return any(p in TARGET_CATEGORY_PARTS for p in parts)


def _followers_number(value):
    try:
        return float(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _fmt_followers(value):
    n = _followers_number(value)
    if n is None:
        return '未知'
    if n >= 10000:
        return (f'{n / 10000:.1f}'.replace('.0', '') + ' 万')
    return f'{int(n):,}'


def _result(key, label, emoji, summary, gaps=None):
    gaps = gaps or []
    return {
        'key': key,
        'label': label,
        'emoji': emoji,
        'summary': summary,
        'gaps': gaps,
        'action': '；'.join(g['action'] for g in gaps),
        'rule_version': RULE_VERSION,
    }


def decide(talent, marks=None):
    """返回四态结论。推断、过期、无来源的值一律不参与加分或判红。"""
    marks = marks or {}
    category_real = _is_real(marks, 'category')
    followers_real = _is_real(marks, 'followers')
    category = talent.get('category')
    followers = talent.get('followers')

    # 只有实测类目可以判红；推断/待核的“不匹配”也不能变成别碰。
    if category_real and _present(category, 'category') and not _category_matches(category):
        return _result(
            'red', '别碰', '🔴',
            f'实测类目为「{str(category).strip()}」，与主推「{TARGET_CATEGORY}」不匹配')

    gaps = []
    if not category_real:
        gaps.append(_category_gap(talent, marks))
    if not followers_real:
        gaps.append(_followers_gap(talent, marks))
    contact_real = _contact_state(talent, marks)
    if not contact_real:
        gaps.append(_contact_gap(talent, marks))
    if gaps and (not category_real or not followers_real):
        return _result('gray', '信息不足', '⚪', '关键判断字段不足，不能给联系结论', gaps)

    followers_n = _followers_number(followers)
    if followers_n is None or not 10000 <= followers_n <= 500000:
        if not contact_real:
            gaps = [_contact_gap(talent, marks)]
        return _result(
            'yellow', '再看看', '🟡',
            f'类目匹配，但粉丝 {_fmt_followers(followers)}不在 1–50 万区间，需商务复核', gaps)

    if not contact_real:
        return _result(
            'yellow', '再看看', '🟡',
            '实测类目匹配、粉丝量级合适，但联系方式不可用', gaps)

    return _result(
        'green', '值得联系', '🟢',
        f'实测类目匹配 · 粉丝 {_fmt_followers(followers)} · 联系方式已核验')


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
    """原地附加 contact_verdict；不修改任何业务字段或库值。"""
    all_marks = read_marks_for(conn, [t.get('id') for t in talents])
    for talent in talents:
        talent['contact_verdict'] = decide(talent, all_marks.get(talent.get('id'), {}))
    return talents
