# -*- coding: utf-8 -*-
"""单1① 守卫（2026-11-23）：_square_decide 判定即双写 B 表（talent_recommendations）。

背景：11-20 起班级交付管道切到即时班后，判定结果只在日报文字里、B 表恒空，
验收网两判据红、传送带假旗。双写 = 源头写（decide 时）+ 交付时兜底解析器
（test_square_report_fallback.py）两层互补。

守卫矩阵：
1. 值得联系（新入库）→ talents 一行 + B 表一行（rec_id=rec_{ymd}_{tid}，
   pipeline_status=recommended，reason_text 走 canonical 单一出口非空，
   snapshot_json 带结构化真值）
2. 幂等：同一候选再判值得联系（duplicate 路径）→ B 表仍只有一行，内容刷新
3. 改判存疑（duplicate 路径）→ 当日 B 表行被删（B 表=当日值得联系集合）
4. 排除（库里已有该抖音号）→ 当日 B 表行被删 + 审计日志 + 不入库
5. 存疑（新候选）→ talents 入库但 B 表零行（存疑不占推荐位）
6. 双写失败不阻断判定主流程（normalize 返回空 ⇒ 静默返回；异常只 log）
"""
import json
import sqlite3
from datetime import datetime

import pytest

import buyin_worker as bw

_CAND = {
    '达人ID': 'v2_testuid_dw', '抖音号': 'DW.test2026', '昵称': '双写测试达人',
    '粉丝指数': 88000, '30天结算额': [20000.0, 50000.0],
    '联系方式可得性': '未披露', '主推类目': ['鞋靴箱包'], '达人等级': '4', '城市': '浙江·杭州',  # 类目随扫描闸(12-12)改宽口径内，锁双写行为不被闸误伤
}

_SCHEMA_TALENTS = '''CREATE TABLE talents (
    id TEXT PRIMARY KEY, name TEXT, avatar TEXT, douyin_id TEXT,
    douyin_uid TEXT, city TEXT, level TEXT, followers INTEGER,
    tags TEXT, category TEXT, contact_wechat TEXT, contact_phone TEXT,
    remark TEXT, created_by TEXT, platform TEXT, status TEXT,
    cooperation_status TEXT, created_at INTEGER, updated_at INTEGER)'''

_SCHEMA_REC = '''CREATE TABLE talent_recommendations (
    rec_id TEXT PRIMARY KEY, rec_date TEXT NOT NULL, talent_id TEXT NOT NULL,
    talent_name TEXT NOT NULL DEFAULT '', matched_rules TEXT NOT NULL DEFAULT '[]',
    reason_text TEXT NOT NULL DEFAULT '', snapshot_json TEXT,
    pipeline_status TEXT NOT NULL DEFAULT 'pending', deal_pid TEXT, gmv REAL,
    refund_flag INTEGER, run_id TEXT,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    UNIQUE(rec_date, talent_id))'''


def _mk_db(tmp_path, monkeypatch):
    db = tmp_path / 'dw.db'
    conn = sqlite3.connect(str(db))
    conn.execute(_SCHEMA_TALENTS)
    conn.execute(_SCHEMA_REC)
    conn.commit()
    conn.close()
    monkeypatch.setattr(bw, 'DB_PATH', db)
    # 锚文件指向 tmp，防误读生产落盘锚（真实日期命中会让 run_id 断言漂移）
    monkeypatch.setattr(bw, 'SQUARE_ANCHOR_FILE', tmp_path / 'anchor.json')
    return db


def _rec_rows(db):
    conn = sqlite3.connect(str(db))
    rows = conn.execute('SELECT rec_id, rec_date, talent_id, talent_name, '
                        'matched_rules, reason_text, snapshot_json, '
                        'pipeline_status FROM talent_recommendations').fetchall()
    conn.close()
    return rows


def test_decide_worthy_double_writes_rec(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    out, code = bw._square_decide({'candidate': _CAND, 'verdict': '值得联系',
                                   'reason': '结算顶格'})
    assert code == 200 and out['inserted']
    rows = _rec_rows(db)
    assert len(rows) == 1
    rec_id, rec_date, tid, name, rules, reason, snap_js, status = rows[0]
    ymd = datetime.now().strftime('%Y%m%d')
    assert rec_id == f'rec_{ymd}_{out["talent_id"]}'
    assert rec_date == datetime.now().strftime('%Y-%m-%d')
    assert tid == out['talent_id'] and name == '双写测试达人'
    assert rules == '[]', 'matched_rules 宁可空存不可编造'
    assert status == 'recommended'
    # canonical 单一出口：结构化真值组装，不含噪音字段
    assert '鞋靴箱包' in reason and '30天结算' in reason
    assert '未披露' not in reason, '联系方式噪音永不入正文'
    snap = json.loads(snap_js)
    assert snap['主推类目'] == ['鞋靴箱包']
    assert snap['30天结算额'] == [20000.0, 50000.0]
    assert snap['粉丝指数'] == 88000


def test_decide_duplicate_worthy_idempotent_refresh(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    bw._square_decide({'candidate': _CAND, 'verdict': '值得联系', 'reason': 'r1'})
    cand2 = dict(_CAND, **{'30天结算额': [30000.0, 60000.0]})
    out, code = bw._square_decide({'candidate': cand2, 'verdict': '值得联系',
                                   'reason': 'r2'})
    assert code == 200 and out['duplicate'] is True and out['inserted'] is False
    rows = _rec_rows(db)
    assert len(rows) == 1, '同日同人幂等：REPLACE 不叠行'
    snap = json.loads(rows[0][6])
    assert snap['30天结算额'] == [30000.0, 60000.0], '内容刷新'


def test_decide_doubtful_after_worthy_removes_rec(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    bw._square_decide({'candidate': _CAND, 'verdict': '值得联系', 'reason': 'r'})
    out, code = bw._square_decide({'candidate': _CAND, 'verdict': '存疑',
                                   'reason': '再看看'})
    assert code == 200 and out['duplicate'] is True
    assert _rec_rows(db) == [], '存疑改判：当日推荐位撤下（delete）'


def test_decide_reject_removes_rec_and_audits(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    bw._square_decide({'candidate': _CAND, 'verdict': '值得联系', 'reason': 'r'})
    rejects = tmp_path / 'rejects.jsonl'
    monkeypatch.setattr(bw, 'SQUARE_REJECTS_LOG', rejects)
    out, code = bw._square_decide({'candidate': _CAND, 'verdict': '排除',
                                   'reason': '数据存疑'})
    assert code == 200 and out['inserted'] is False
    assert _rec_rows(db) == [], '排除改判：当日推荐位撤下'
    assert len(rejects.read_text(encoding='utf-8').strip().splitlines()) == 1


def test_decide_doubtful_new_talent_no_rec(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    out, code = bw._square_decide({'candidate': _CAND, 'verdict': '存疑',
                                   'reason': '再观察'})
    assert code == 200 and out['inserted']
    assert _rec_rows(db) == [], '存疑不占推荐位：talents 入库但 B 表零行'


def test_double_write_failure_never_blocks_decide(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    # B 表被「拿走」⇒ 双写 INSERT 必炸；判定主流程（talents 入库）必须照走
    conn = sqlite3.connect(str(db))
    conn.execute('DROP TABLE talent_recommendations')
    conn.commit()
    conn.close()
    out, code = bw._square_decide({'candidate': _CAND, 'verdict': '值得联系',
                                   'reason': 'r'})
    assert code == 200 and out['ok'] and out['inserted']


# ── canonical「每日推荐」段系统兜底（dq_ab39888f5c49，11-23）──

_RECS = [
    {'talent_id': 'tal_sq_aaa111', 'talent_name': '挖宝小泽🌟',
     'reason_text': '个护家清主推命中，30天结算额下沿1万元'},
    {'talent_id': 'tal_sq_bbb222', 'talent_name': '小新大王',
     'reason_text': '个护家清主推命中，30天结算额下沿2.5万元'},
]


def test_canonical_section_passthrough_when_present():
    body = '导语\n【每日推荐】\n1. 旧格式某人（tal_x）｜理由\n\n别的段'
    assert bw._square_ensure_canonical_section(body, _RECS) == body


def test_canonical_section_appended_and_acceptance_parseable():
    """与验收脚本 extract_section 跨模块对拍：补齐段必须被识别为恰好 N 条目。"""
    import importlib.util as _il
    spec = _il.spec_from_file_location(
        'check_daily',
        __file__.replace('tests/test_square_double_write.py',
                         'scripts/check_daily_recommendations.py'))
    chk = _il.module_from_spec(spec)
    spec.loader.exec_module(chk)
    out = bw._square_ensure_canonical_section('今日深看5 | 新增3 | 排除2', _RECS)
    entries, heading = chk.extract_section(out)
    assert heading.startswith('【每日推荐】')
    assert len(entries) == 2          # 段尾注记行不得产生幻条目
    assert all(chk.RECO_RE.match(e.strip()) for e in entries)
    assert '挖宝小泽🌟' in entries[0] and '小新大王' in entries[1]


def test_canonical_section_empty_reason_and_empty_recs():
    out = bw._square_ensure_canonical_section('正文', [
        {'talent_id': 'tal_sq_ccc333', 'talent_name': '某人'}])
    assert '1. 某人（tal_sq_ccc333）' in out and '｜' not in out.splitlines()[2]
    # 零名单不造段
    assert bw._square_ensure_canonical_section('正文', []) == '正文'
    assert bw._square_ensure_canonical_section('正文', None) == '正文'


def test_canonical_section_capped_at_15():
    recs = [{'talent_id': f'tal_sq_x{i:03d}', 'talent_name': f'达人{i}'}
            for i in range(20)]
    out = bw._square_ensure_canonical_section('', recs)
    assert '15. 达人14' in out and '16.' not in out


def test_write_report_wires_canonical_repair(tmp_path, monkeypatch):
    """端到端：_square_write_report 对缺段正文自动补齐（临时库，不碰 data/）。"""
    db = tmp_path / 'w.db'
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE notifications (id TEXT, user_id TEXT, agent_id TEXT, "
                 "type TEXT, title TEXT, content TEXT, read INTEGER, created_at INTEGER)")
    conn.execute("CREATE TABLE emp_duties (agent_id TEXT, supervisor_agent_id TEXT, "
                 "zero_streak INTEGER, duty_name TEXT, last_run_at INTEGER, "
                 "last_run_summary TEXT, updated_at INTEGER)")
    conn.execute("INSERT INTO emp_duties VALUES ('emp_xiaotuo','',0,'达人筛选专员',0,'',0)")
    conn.execute("CREATE TABLE talent_recommendations (rec_id TEXT PRIMARY KEY, "
                 "rec_date TEXT, talent_id TEXT, talent_name TEXT, matched_rules TEXT, "
                 "reason_text TEXT, snapshot_json TEXT, pipeline_status TEXT, "
                 "deal_pid TEXT, gmv REAL, refund_flag INTEGER, run_id TEXT, "
                 "created_at INTEGER, updated_at INTEGER)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(bw, 'DB_PATH', db)
    bw._square_write_report(
        '今日深看5 | 新增2 | 排除3 | 建议人工过目：甲、乙',
        '今日深看5 | 新增2 | 排除3（主因重复）',  # 正文无 canonical 段
        agent_id=bw.SQUARE_DUTY_AGENT, recommendations=_RECS,
        run_id='ssq_testrun_1')
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT content FROM notifications WHERE agent_id='emp_xiaotuo' "
                       "AND title NOT LIKE '%抄送%' ORDER BY created_at DESC LIMIT 1").fetchone()
    conn.close()
    assert '【每日推荐】' in row[0]
    assert '1. 挖宝小泽🌟（tal_sq_aaa111）' in row[0]


# ── rec 来源第三层（dq_46a10c818b8e，11-23 晚）：本班 square_judgment 判定数据 ──

import time as _time

_DAY0_MS = int(_time.mktime(_time.strptime(
    datetime.now().strftime('%Y-%m-%d'), '%Y-%m-%d'))) * 1000


def _mk_talent(conn, tid, name, judged_at, verdict='值得联系', reason='r',
               category='个护家清', followers=10000):
    import json as _json
    remark = _json.dumps({
        'square_judgment': {'verdict': verdict, 'reason': reason,
                            'judged_at': judged_at, 'judged_by': 'emp_xiaotuo'},
        'sale_d30': [10000.0, 25000.0],
    }, ensure_ascii=False)
    conn.execute(
        'INSERT INTO talents (id, name, followers, category, remark) VALUES (?,?,?,?,?)',
        (tid, name, followers, category, remark))


def _mk_shift_db(tmp_path, monkeypatch):
    db = _mk_db(tmp_path, monkeypatch)
    conn = sqlite3.connect(str(db))
    _mk_talent(conn, 'tal_sq_s1', '本班甲', _DAY0_MS + 7200000)
    _mk_talent(conn, 'tal_sq_s2', '本班乙', _DAY0_MS + 7800000)
    _mk_talent(conn, 'tal_sq_s3', '早班丙', _DAY0_MS + 1800000)      # 早于 job started
    _mk_talent(conn, 'tal_sq_s4', '存疑丁', _DAY0_MS + 7500000,
               verdict='存疑')
    _mk_talent(conn, 'tal_sq_s5', '昨日戊', _DAY0_MS - 86400000)      # 昨天判定
    conn.commit(); conn.close()
    return db


_RUN = 'ssq_shift3rd_test'


def _arm_job(monkeypatch):
    monkeypatch.setitem(bw.JOBS, _RUN,
                        {'status': 'done', 'started': _DAY0_MS + 3600000})


def test_third_layer_source_priority(tmp_path, monkeypatch):
    db = _mk_shift_db(tmp_path, monkeypatch)
    _arm_job(monkeypatch)
    conn = sqlite3.connect(str(db))
    # ① payload 优先：非空即 payload，第三层不触发
    recs, src = bw._square_report_rec_source(
        [{'talent_id': 'x'}], '正文无段', conn, _RUN)
    assert src == 'payload' and len(recs) == 1
    # ② payload 空 + 正文可解析 → report_text（早于第三层）
    # （编号段路径 1 命中即返回，canonical 段格式本身是强信任，不查库）
    body = ('导语\n每日推荐 1 人\n'
            '1. 某人（tal_sq_zzz999）｜理由\nrun=' + _RUN)
    recs, src = bw._square_report_rec_source(None, body, conn, _RUN)
    assert src == 'report_text' and [r['talent_name'] for r in recs] == ['某人']
    # ③ 两层全空 + 本班有判定 → shift_judgments
    recs, src = bw._square_report_rec_source(None, '今日深看5 无可解析段', conn, _RUN)
    assert src == 'shift_judgments'
    names = [r['talent_name'] for r in recs]
    assert names == ['本班甲', '本班乙'], (
        '判定时间序先判先得；早班/存疑/昨日一律不捞：' + str(names))
    # ④ run_id 非 ssq_ ⇒ 第三层直接不启用（异锚防护）
    recs, src = bw._square_report_rec_source(None, '无可解析', conn, 'turn-uuid-1')
    assert src == 'none' and recs == []
    conn.close()


def test_third_layer_snapshot_shape(tmp_path, monkeypatch):
    db = _mk_shift_db(tmp_path, monkeypatch)
    _arm_job(monkeypatch)
    conn = sqlite3.connect(str(db))
    recs = bw._square_recs_from_shift_judgments(conn, _RUN)
    assert len(recs) == 2
    r0 = recs[0]
    assert r0['talent_id'] == 'tal_sq_s1' and r0['reason_text'] == 'r'
    assert r0['snapshot']['sale_d30'] == [10000.0, 25000.0]
    assert r0['snapshot']['tags'] == ['个护家清']
    assert r0['snapshot']['followers'] == 10000
    assert 'matched_rules' not in r0, '宁空勿编：不 set，归一化层置 []'
    rows = bw._square_normalize_recs(recs, _DAY0_MS + 8000000, _RUN)
    assert rows[0][4] == '[]', 'matched_rules 落库必须空数组'
    conn.close()


def test_write_report_third_layer_end_to_end(tmp_path, monkeypatch):
    """端到端（17:30 班掉链场景复现）：payload 空 + 正文无可解析 ⇒ 日报带段 +
    B 表双写，检查2c 对拍该班 ≥1。"""
    db = tmp_path / 'w3.db'
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE notifications (id TEXT, user_id TEXT, agent_id TEXT, "
                 "type TEXT, title TEXT, content TEXT, read INTEGER, created_at INTEGER)")
    conn.execute("CREATE TABLE emp_duties (agent_id TEXT, supervisor_agent_id TEXT, "
                 "zero_streak INTEGER, duty_name TEXT, last_run_at INTEGER, "
                 "last_run_summary TEXT, updated_at INTEGER)")
    conn.execute("INSERT INTO emp_duties VALUES ('emp_xiaotuo','',0,'达人筛选专员',0,'',0)")
    conn.execute("CREATE TABLE talent_recommendations (rec_id TEXT PRIMARY KEY, "
                 "rec_date TEXT, talent_id TEXT, talent_name TEXT, matched_rules TEXT, "
                 "reason_text TEXT, snapshot_json TEXT, pipeline_status TEXT, "
                 "deal_pid TEXT, gmv REAL, refund_flag INTEGER, run_id TEXT, "
                 "created_at INTEGER, updated_at INTEGER)")
    conn.execute(_SCHEMA_TALENTS)
    conn.commit(); conn.close()
    monkeypatch.setattr(bw, 'DB_PATH', db)
    _arm_job(monkeypatch)
    conn = sqlite3.connect(str(db))
    _mk_talent(conn, 'tal_sq_e2e1', '端到端甲', _DAY0_MS + 7200000,
               reason='结算顶格，主推命中')
    conn.commit(); conn.close()
    bw._square_write_report(
        '今日深看5 | 新增1 | 排除0',
        '今日深看5 | 新增1（判定人正文「无法定位达人」，无可解析段）',
        agent_id=bw.SQUARE_DUTY_AGENT, recommendations=None, run_id=_RUN)
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT content FROM notifications WHERE agent_id='emp_xiaotuo' "
                       "AND title NOT LIKE '%抄送%' ORDER BY created_at DESC LIMIT 1").fetchone()
    recs = conn.execute("SELECT talent_name, run_id FROM talent_recommendations "
                        "WHERE rec_date=?", (datetime.now().strftime('%Y-%m-%d'),)).fetchall()
    conn.close()
    assert '【每日推荐】' in row[0], '第三层名单必须触发生成 canonical 段'
    assert '1. 端到端甲（tal_sq_e2e1）' in row[0]
    assert len(recs) == 1 and recs[0][0] == '端到端甲' and recs[0][1] == _RUN


def test_third_layer_no_judgments_no_fabrication(tmp_path, monkeypatch):
    """本班无判定数据 ⇒ 三层全空，不造段不造行（17:30 班的『无段』是诚实态，
    第三层只救『判定做了但链断了』，不救『真没产出』）。"""
    db = _mk_db(tmp_path, monkeypatch)   # talents 表空
    _arm_job(monkeypatch)
    conn = sqlite3.connect(str(db))
    recs, src = bw._square_report_rec_source(None, '今日深看5 零产出', conn, _RUN)
    assert src == 'none' and recs == []
    conn.close()
