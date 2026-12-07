# -*- coding: utf-8 -*-
"""P0-2 列表结论：只信实测类目/粉丝，四态穷举，灰行必须有缺口与补法。"""
import sqlite3

import pytest

import field_marks as fm
import talent_verdict as tv


def real(*fields):
    return {field: {'tier': '实测', 'source': 'test', 'at': 1} for field in fields}


def base(**kw):
    row = {
        'id': 'tal_x', 'name': '测试达人', 'category': '鞋靴箱包',
        'followers': 122000,
    }
    row.update(kw)
    return row


def assert_actionable_gray(result, *fields):
    assert result['key'] == 'gray'
    assert result['label'] == '信息不足'
    assert fields == tuple(g['field'] for g in result['gaps'])
    for gap in result['gaps']:
        assert gap['status'] in ('未采集', '待核')
        assert gap['action']
    assert result['action']
    assert '联系方式' not in str(result)


def test_green_requires_real_category_and_followers_only():
    result = tv.decide(base(), real('category', 'followers'))
    assert result['key'] == 'green'
    assert result['label'] == '值得联系'
    assert '12.2 万' in result['summary']
    assert result['gaps'] == []
    assert result['rule_version'] == 'p0-2-v2-category-followers-only'


@pytest.mark.parametrize('field,value', [
    ('category', '美妆'),
    ('followers', 122000),
])
def test_estimated_or_stale_values_never_participate(field, value):
    marks = real('category', 'followers')
    marks[field]['tier'] = '估算'
    result = tv.decide(base(**{field: value}), marks)
    # 推断为不匹配也不能借非实测值判红。
    assert_actionable_gray(result, field)


def test_existing_value_without_source_is_pending_not_real():
    result = tv.decide(base(), {})
    assert_actionable_gray(result, 'category', 'followers')
    assert [g['status'] for g in result['gaps']] == ['待核', '待核']


def test_empty_shell_is_gray_with_two_actions():
    result = tv.decide(base(category='', followers=0), {})
    assert_actionable_gray(result, 'category', 'followers')
    assert [g['status'] for g in result['gaps']] == ['未采集', '未采集']


def test_contact_absence_presence_and_verification_never_change_result():
    marks = real('category', 'followers')
    variants = [
        base(),
        base(contact_wechat='wx_unverified'),
        base(contact_phone='13800000000', wechat='wx_unverified'),
    ]
    results = [tv.decide(row, marks) for row in variants]
    verified = tv.decide(base(contact_wechat='wx_real'), real('category', 'followers', 'contact_wechat'))
    for result in results + [verified]:
        assert result['key'] == 'green'
        assert result['gaps'] == []
        assert result['action'] == ''
        assert '联系方式' not in str(result)


def test_real_mismatched_category_is_red_even_with_other_gaps():
    result = tv.decide(base(category='美妆', followers=0), real('category'))
    assert result['key'] == 'red'
    assert result['label'] == '别碰'
    assert '美妆' in result['summary']
    assert result['gaps'] == []


@pytest.mark.parametrize('followers', [9999, 500001, 680000])
def test_out_of_range_fans_are_yellow_not_green(followers):
    result = tv.decide(base(followers=followers), real('category', 'followers'))
    assert result['key'] == 'yellow'
    assert '1–50 万' in result['summary']
    assert result['gaps'] == []


@pytest.mark.parametrize('followers', [10000, 500000])
def test_fans_range_boundaries_are_inclusive(followers):
    result = tv.decide(base(followers=followers), real('category', 'followers'))
    assert result['key'] == 'green'


@pytest.mark.parametrize('category', ['鞋靴箱包/服饰内衣', '服饰内衣/鞋靴', '箱包'])
def test_multi_category_matching(category):
    result = tv.decide(base(category=category), real('category', 'followers'))
    assert result['key'] == 'green'


def test_attach_batch_reads_marks_and_never_changes_business_fields():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    fm.ensure_marks_schema(conn)
    rows = [base(), base(id='tal_y', name='无联系方式达人')]
    for talent_id in ('tal_x', 'tal_y'):
        fm.write_marks(conn, talent_id, ['category', 'followers'], '实测', 'test', at=1)
    before = [dict(r) for r in rows]
    tv.attach_list_verdicts(conn, rows)
    assert [row['contact_verdict']['key'] for row in rows] == ['green', 'green']
    for row, old in zip(rows, before):
        assert {k: v for k, v in row.items() if k != 'contact_verdict'} == old
    conn.close()
