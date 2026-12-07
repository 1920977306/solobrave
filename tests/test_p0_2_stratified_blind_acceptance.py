import copy
import sqlite3

from scripts import p0_2_stratified_blind_acceptance as blind


def make_db(tmp_path):
    path = tmp_path / 'blind.db'
    conn = sqlite3.connect(path)
    conn.executescript('''
        CREATE TABLE products (category TEXT, status TEXT);
        CREATE TABLE talents (
            id TEXT PRIMARY KEY, name TEXT, tier TEXT, category TEXT,
            category_distribution TEXT, followers INTEGER,
            rating_score REAL, total_shops INTEGER
        );
        CREATE TABLE talent_field_marks (
            talent_id TEXT, field TEXT, tier TEXT, source TEXT, at TEXT
        );
        INSERT INTO products VALUES ('鞋靴/凉鞋', 'active');
        INSERT INTO products VALUES ('鞋靴箱包/靴子', 'active');
    ''')
    talents = [
        ('green', '绿样例', 'prospect', '鞋靴', None, 120000, 5.0, 31),
        ('yellow', '黄样例', 'prospect', '鞋靴', None, 5000, None, None),
        ('gray', '灰样例', 'prospect', '鞋靴', None, 6000000, None, None),
        ('red', '红样例', 'prospect', '母婴宠物', None, None, None, None),
    ]
    conn.executemany('INSERT INTO talents VALUES (?,?,?,?,?,?,?,?)', talents)
    real_fields = {
        'green': ('category', 'followers', 'rating_score', 'total_shops'),
        'yellow': ('category', 'followers'),
        'gray': ('category', 'followers'),
        'red': ('category',),
    }
    for talent_id, fields in real_fields.items():
        for field in fields:
            conn.execute(
                'INSERT INTO talent_field_marks VALUES (?,?,?,?,?)',
                (talent_id, field, '实测', 'test', '2026-12-07'))
    conn.commit()
    conn.close()
    return path


def evaluate(path):
    conn = blind.connect_readonly(path)
    try:
        rows = blind.production_rows(conn)
        marks = blind.load_marks(conn)
        benchmark = blind.independent_benchmark(conn)
        sample = blind.choose_sample(rows, 'fixed-test-seed', 6)
        comparisons = [blind.compare_row(r, marks.get(r['id'], {}), benchmark) for r in sample]
        return rows, comparisons, blind.summarize(comparisons, rows, 'fixed-test-seed')
    finally:
        conn.close()


def test_four_colors_and_metrics_are_independent(tmp_path):
    rows, comparisons, summary = evaluate(make_db(tmp_path))
    assert len(comparisons) == 4
    assert [r['expected']['color'] for r in comparisons] == ['green', 'yellow', 'gray', 'red']
    assert summary['conclusion_correct'] == 4
    assert summary['info_rows'] == 3
    assert summary['info_correct'] == 3
    assert summary['passed'] is True
    assert all(r['contact_verdict']['rule_version'] == 'p0-2-v5-evidence-red' for r in rows)


def test_sampling_is_deterministic(tmp_path):
    path = make_db(tmp_path)
    conn = blind.connect_readonly(path)
    try:
        rows = blind.production_rows(conn)
        first = [r['id'] for r in blind.choose_sample(rows, 'same-seed', 2)]
        second = [r['id'] for r in blind.choose_sample(rows, 'same-seed', 2)]
        assert first == second
    finally:
        conn.close()


def test_negative_control_catches_wrong_score_and_untrusted_points(tmp_path):
    _, comparisons, _ = evaluate(make_db(tmp_path))
    yellow = copy.deepcopy(next(r for r in comparisons if r['id'] == 'yellow'))
    yellow['actual']['score_parts']['rating'] = 20
    yellow['actual']['score'] = 70
    yellow['actual']['key'] = 'green'
    yellow['actual']['score_text'] = '类目40+粉丝10+评分20+店铺0=70'
    talent = {'id': 'yellow', 'name': '黄样例', 'category': '鞋靴',
              'followers': 5000, 'rating_score': None, 'total_shops': None,
              'contact_verdict': yellow['actual']}
    result = blind.compare_row(talent, {'category': {'tier': '实测'},
                                       'followers': {'tier': '实测'}}, {'鞋靴'})
    assert result['conclusion_ok'] is False
    assert result['info_ok'] is False
    assert 'rating_score:untrusted_scored' in result['info_errors']


def test_negative_control_catches_missing_gray_gap(tmp_path):
    _, comparisons, _ = evaluate(make_db(tmp_path))
    gray = copy.deepcopy(next(r for r in comparisons if r['id'] == 'gray'))
    gray['actual']['gaps'] = []
    talent = {'id': 'gray', 'name': '灰样例', 'category': '鞋靴',
              'followers': 6000000, 'rating_score': None, 'total_shops': None,
              'contact_verdict': gray['actual']}
    result = blind.compare_row(talent, {'category': {'tier': '实测'},
                                       'followers': {'tier': '实测'}}, {'鞋靴'})
    assert result['conclusion_ok'] is True
    assert result['info_ok'] is False
    assert result['info_errors'] == ['gray_gaps']


def test_report_contains_both_metrics(tmp_path):
    _, comparisons, summary = evaluate(make_db(tmp_path))
    prefix = tmp_path / 'report'
    blind.write_reports(prefix, comparisons, summary)
    md = prefix.with_suffix('.md').read_text(encoding='utf-8')
    csv_text = prefix.with_suffix('.csv').read_text(encoding='utf-8-sig')
    assert '规则一致 4/4（100.0%）' in md
    assert '规则一致不等于商务真值正确' in md
    assert '信息不足 3/3（100.0%）' in md
    assert '绿样例' in csv_text and '红样例' in csv_text
    assert '\r' not in csv_text
