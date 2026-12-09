# -*- coding: utf-8 -*-
"""P0-2 块2：商品类目基准、100 分制、阈值与灰层分档。"""
import json
import sqlite3

import pytest

import field_marks as fm
import talent_verdict as tv


def real(*fields):
    return {field: {'tier': '实测', 'source': 'test', 'at': 1} for field in fields}


def base(**kw):
    row = {
        'id': 'tal_x', 'name': '测试达人', 'category': '鞋靴箱包',
        'followers': 122000, 'rating_score': 5.0, 'total_shops': 10,
    }
    row.update(kw)
    return row


def benchmark(*categories):
    return {'source': 'test.products', 'categories': set(categories or ('鞋靴',))}


def test_full_score_is_100_green_with_visible_breakdown():
    result = tv.decide(base(), real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['key'] == 'green'
    assert result['score'] == 100
    assert result['score_parts'] == {'category': 40, 'followers': 25, 'rating': 20, 'shops': 15}
    assert result['score_text'] == '类目40+粉丝25+评分20+店铺15=100'
    assert result['rule_version'] == 'p0-2-v5-evidence-red'


def test_related_category_requires_real_distribution_evidence():
    talent = base(category='服饰内衣', category_distribution=json.dumps({'鞋靴箱包': 8.79}))
    marks = real('category', 'followers', 'rating_score', 'total_shops', 'category_distribution')
    result = tv.decide(talent, marks)
    assert result['score_parts']['category'] == 25
    assert result['score'] == 85
    assert result['key'] == 'green'
    marks['category_distribution']['tier'] = '估算'
    assert tv.decide(talent, marks)['score_parts']['category'] == 0


def test_lumama_cannot_stay_red_when_primary_category_is_in_active_products():
    talent = base(id='tal_lumama', category='服饰内衣', total_shops=25)
    marks = real('category', 'followers', 'rating_score', 'total_shops')
    result = tv.decide(talent, marks, benchmark('鞋靴', '服饰内衣'))
    assert result['key'] in ('green', 'yellow')
    assert result['score'] == 100


@pytest.mark.parametrize('followers,expected', [
    (4999, 0), (5000, 10), (9999, 10), (10000, 25), (500000, 25),
    (500001, 10), (1000000, 10), (1000001, 0), (0, 0), (None, 0),
])
def test_followers_score_boundaries(followers, expected):
    result = tv.decide(base(followers=followers), real('followers'))
    assert result['score_parts']['followers'] == expected


@pytest.mark.parametrize('rating,expected', [
    (5.0, 20), (4.5, 20), (4.4, 10), (4.0, 10), (3.9, 0), (None, 0), ('', 0),
])
def test_rating_score_boundaries(rating, expected):
    result = tv.decide(base(rating_score=rating), real('rating_score'))
    assert result['score_parts']['rating'] == expected


@pytest.mark.parametrize('shops,expected', [(10, 15), (5, 15), (4, 8), (3, 8), (2, 0), (1, 0), (0, 0), (None, 0)])
def test_shops_score_boundaries(shops, expected):
    result = tv.decide(base(total_shops=shops), real('total_shops'))
    assert result['score_parts']['shops'] == expected


def test_non_real_values_score_zero_instead_of_becoming_positive_evidence():
    fields = ('category', 'followers', 'rating_score', 'total_shops', 'category_distribution')
    marks = real(*fields)
    for field in fields:
        marks[field]['tier'] = '过期'
    result = tv.decide(base(category_distribution=json.dumps({'鞋靴': 20})), marks)
    assert result['score'] == 0
    assert result['key'] == 'gray'
    assert result['gray_kind'] == 'multiple'
    assert result['label'] == '两个都缺'
    assert [g['field'] for g in result['gaps']] == ['category', 'followers']


def test_threshold_65_is_green_with_only_category_and_followers():
    talent = base(rating_score=0, total_shops=0)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 65
    assert result['key'] == 'green'


def test_threshold_50_is_yellow():
    talent = base(category='美妆', rating_score=4.2, total_shops=5)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 50
    assert result['key'] == 'yellow'


def test_threshold_45_is_yellow():
    talent = base(category='服饰内衣', category_distribution=json.dumps({'鞋靴': 10}),
                  followers=0, total_shops=0)
    result = tv.decide(talent, real('category', 'category_distribution', 'followers',
                                    'rating_score', 'total_shops'))
    assert result['score'] == 45
    assert result['key'] == 'yellow'


def test_threshold_30_is_gray_multiple():
    talent = base(category='美妆', followers=5000, rating_score=5, total_shops=0)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 30
    assert result['key'] == 'gray'
    assert result['gray_kind'] == 'multiple'
    assert result['label'] == '两个都缺'
    assert result['summary'] == '类目和粉丝都待补'


def test_threshold_25_is_gray_only_category():
    talent = base(category='美妆', rating_score=0, total_shops=0)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 25
    assert result['key'] == 'gray'
    assert result['gray_kind'] == 'only_category'


def test_below_25_is_red_with_score_breakdown():
    talent = base(category='美妆', followers=0, rating_score=5, total_shops=0)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 20
    assert result['key'] == 'red'
    assert result['score_text'] == '类目0+粉丝0+评分20+店铺0=20'


def test_gray_only_category_has_exact_copy_and_one_gap():
    talent = base(category='美妆', rating_score=0, total_shops=3)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 33
    assert result['gray_kind'] == 'only_category'
    assert result['label'] == '只缺类目'
    assert result['summary'] == '类目待补，粉丝已达标'
    assert [g['field'] for g in result['gaps']] == ['category']


def test_gray_only_followers_has_exact_copy_and_one_gap():
    talent = base(followers=0, rating_score=0, total_shops=0)
    result = tv.decide(talent, real('category', 'followers', 'rating_score', 'total_shops'))
    assert result['score'] == 40
    assert result['gray_kind'] == 'only_followers'
    assert result['label'] == '只缺粉丝'
    assert result['summary'] == '粉丝待补，类目已匹配'
    assert [g['field'] for g in result['gaps']] == ['followers']


def test_contact_fields_never_affect_score_or_gaps():
    marks = real('category', 'followers', 'rating_score', 'total_shops')
    plain = tv.decide(base(), marks)
    with_contact = tv.decide(base(contact_wechat='wx', contact_phone='13800000000'), marks)
    assert plain == with_contact
    assert '联系方式' not in str(with_contact)


def test_product_benchmark_active_dedupe_and_distribution_fallback():
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE products (category TEXT, status TEXT)')
    conn.execute('CREATE TABLE talents (category_distribution TEXT)')
    conn.executemany('INSERT INTO products VALUES (?,?)', [
        ('鞋靴/凉鞋', 'active'), ('鞋靴/靴子', 'active'),
        ('服饰内衣/女装', 'active'), ('食品饮料/瓜子', 'archived'), ('', 'active'),
    ])
    active = tv.load_category_benchmark(conn)
    assert active['source'] == 'products.active.category'
    assert active['categories'] == {'鞋靴', '服饰内衣'}
    conn.execute('DELETE FROM products')
    conn.execute('INSERT INTO talents VALUES (?)', (json.dumps({'鞋靴箱包': 8.79, '个护家清': 10}),))
    fallback = tv.load_category_benchmark(conn)
    assert fallback['source'] == 'talents.category_distribution'
    assert fallback['categories'] == {'鞋靴', '个护家清'}
    conn.close()


def test_attach_batch_uses_one_benchmark_and_never_changes_business_fields():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    fm.ensure_marks_schema(conn)
    conn.execute('CREATE TABLE products (category TEXT, status TEXT)')
    conn.execute("INSERT INTO products VALUES ('鞋靴/凉鞋','active')")
    rows = [base(), base(id='tal_y', name='无联系方式达人')]
    for talent_id in ('tal_x', 'tal_y'):
        fm.write_marks(conn, talent_id, ['category', 'followers', 'rating_score', 'total_shops'],
                       '实测', 'test', at=1)
    before = [dict(r) for r in rows]
    tv.attach_list_verdicts(conn, rows)
    assert [row['contact_verdict']['score'] for row in rows] == [100, 100]
    assert [row['contact_verdict']['key'] for row in rows] == ['green', 'green']
    for row, old in zip(rows, before):
        assert {k: v for k, v in row.items() if k != 'contact_verdict'} == old
    conn.close()
