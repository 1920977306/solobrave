# -*- coding: utf-8 -*-
"""扫描侧准入三闸（老大 2026-12-12 02:5x 拍板两档制，dq_f20d82a41fd5）。

_square_decide 新人入库前接 collect_admission.gate（与重采三闸同一真源）：
- 第一档：类目明确不在宽口径 / 粉丝明确低于准入线 → 不入库 + square_rejects 审计
  （省后续分层/清洗/采集全链成本）；
- 第二档：字段缺失 → 照入，remark.admission_pending=true 进待确认区；
- 只拦正面证据不满足，字段缺失不猜；
- duplicate（已入库）路径不过闸——重采由 _collect_body 侧三闸把守。
"""
import json
import sqlite3

import pytest

import buyin_worker as bw

_BASE = {
    '达人ID': 'v2_gate_uid', '抖音号': 'GATE.test2026', '昵称': '闸测试达人',
    '粉丝指数': 88000, '30天结算额': [20000.0, 50000.0],
    '联系方式可得性': '未披露', '主推类目': ['鞋靴箱包'], '达人等级': '4',
    '城市': '浙江·杭州',
}

# 真实表结构拷自 test_square_double_write.py（与生产 schema 对齐）
_SCHEMA_TALENTS = '''CREATE TABLE talents (
    id TEXT PRIMARY KEY, name TEXT, avatar TEXT, douyin_id TEXT,
    douyin_uid TEXT, city TEXT, level TEXT, followers INTEGER,
    tags TEXT, category TEXT, contact_wechat TEXT, contact_phone TEXT,
    remark TEXT, created_by TEXT, platform TEXT, status TEXT,
    cooperation_status TEXT, created_at INTEGER, updated_at INTEGER)'''


def _mk_db(tmp_path, monkeypatch):
    db = tmp_path / 'gate.db'
    conn = sqlite3.connect(str(db))
    conn.execute(_SCHEMA_TALENTS)
    conn.commit()
    conn.close()
    monkeypatch.setattr(bw, 'DB_PATH', db)
    monkeypatch.setattr(bw, 'SQUARE_ANCHOR_FILE', tmp_path / 'anchor.json')
    rejects = tmp_path / 'rejects.jsonl'
    monkeypatch.setattr(bw, 'SQUARE_REJECTS_LOG', rejects)
    return db, rejects


def _cand(**kw):
    c = dict(_BASE)
    c.update(kw)
    return c


def _talent_rows(db):
    conn = sqlite3.connect(str(db))
    rows = conn.execute('SELECT id, name, remark FROM talents').fetchall()
    conn.close()
    return rows


def test_bad_category_hard_rejected_and_audited(tmp_path, monkeypatch):
    """第一档·类目明确不对：不入库 + 审计留痕（12-10 那 147 个类目不匹配的大头）。"""
    db, rejects = _mk_db(tmp_path, monkeypatch)
    cand = _cand(**{'抖音号': 'GATE.badcat1', '昵称': '生鲜小李',
                    '主推类目': ['生鲜'], '粉丝指数': 88000})
    out, code = bw._square_decide({'candidate': cand, 'verdict': '值得联系',
                                   'reason': 'r'})
    assert code == 200 and out.get('gated') is True and out.get('inserted') is False
    assert any('类目' in r for r in out.get('gate_reasons', []))
    assert _talent_rows(db) == []
    lines = [json.loads(x) for x in rejects.read_text(encoding='utf-8').splitlines()]
    assert any(x.get('verdict') == '准入闸拦截' and '生鲜小李' in
               json.dumps(x.get('candidate'), ensure_ascii=False) for x in lines)


def test_low_followers_hard_rejected(tmp_path, monkeypatch):
    """第一档·粉丝明确不够（非产业带名 10000 线）：不入库。"""
    db, _ = _mk_db(tmp_path, monkeypatch)
    cand = _cand(**{'抖音号': 'GATE.lowfans1', '昵称': '平平好物',
                    '主推类目': ['鞋靴箱包'], '粉丝指数': 500})
    out, code = bw._square_decide({'candidate': cand, 'verdict': '值得联系',
                                   'reason': 'r'})
    assert code == 200 and out.get('gated') is True and out.get('inserted') is False
    assert any('粉丝' in r for r in out.get('gate_reasons', []))
    assert _talent_rows(db) == []


def test_industry_name_followers_exception(tmp_path, monkeypatch):
    """产业带名（含「箱包」）粉丝放宽到 3000：3500 粉应放行入库。"""
    db, _ = _mk_db(tmp_path, monkeypatch)
    cand = _cand(**{'抖音ID': '', '达人ID': 'v2_gate_ind', '抖音号': 'GATE.ind1',
                    '昵称': '阿芳箱包工厂店达人号',
                    '主推类目': ['鞋靴箱包'], '粉丝指数': 3500})
    out, code = bw._square_decide({'candidate': cand, 'verdict': '值得联系',
                                   'reason': 'r'})
    assert code == 200 and out.get('inserted') is True and not out.get('gated')


def test_missing_fields_inserted_with_pending_flag(tmp_path, monkeypatch):
    """第二档·字段缺失：照入 + admission_pending 标（进待确认区），闸不猜。"""
    db, _ = _mk_db(tmp_path, monkeypatch)
    cand = _cand(**{'抖音号': 'GATE.miss1', '昵称': '信息不全的达人',
                    '主推类目': [], '粉丝指数': 0})
    out, code = bw._square_decide({'candidate': cand, 'verdict': '存疑',
                                   'reason': 'r'})
    assert code == 200 and out.get('inserted') is True
    rows = _talent_rows(db)
    assert len(rows) == 1
    remark = json.loads(rows[0][2] or '{}')
    assert remark.get('admission_pending') is True


def test_qualified_newcomer_clean_insert(tmp_path, monkeypatch):
    """正常新人（类目粉线双满足）：照入且不带 admission_pending。"""
    db, _ = _mk_db(tmp_path, monkeypatch)
    out, code = bw._square_decide({'candidate': _cand(), 'verdict': '值得联系',
                                   'reason': 'r'})
    assert code == 200 and out.get('inserted') is True
    rows = _talent_rows(db)
    assert len(rows) == 1
    remark = json.loads(rows[0][2] or '{}')
    assert 'admission_pending' not in remark


def test_doubtful_verdict_also_gated(tmp_path, monkeypatch):
    """存疑 + 类目不对：同样第一档拦（verdict 不豁免闸）。"""
    db, _ = _mk_db(tmp_path, monkeypatch)
    cand = _cand(**{'抖音号': 'GATE.doubt1', '昵称': '个护小王',
                    '主推类目': ['个护家清'], '粉丝指数': 200000})
    out, code = bw._square_decide({'candidate': cand, 'verdict': '存疑',
                                   'reason': 'r'})
    assert code == 200 and out.get('gated') is True and out.get('inserted') is False
    assert _talent_rows(db) == []


def test_duplicate_path_not_gated(tmp_path, monkeypatch):
    """已入库行走 duplicate 路径：不过闸（重采侧三闸另行把守，职责不重叠）。"""
    db, _ = _mk_db(tmp_path, monkeypatch)
    cand = _cand(**{'抖音号': 'GATE.dup1', '昵称': '已在库达人'})
    bw._square_decide({'candidate': cand, 'verdict': '值得联系', 'reason': 'r'})
    # 再判一次，类目换成闸外值——duplicate 路径应照常 duplicate:true，不被闸
    cand2 = _cand(**{'抖音号': 'GATE.dup1', '昵称': '已在库达人',
                     '主推类目': ['生鲜'], '粉丝指数': 50})
    out, code = bw._square_decide({'candidate': cand2, 'verdict': '值得联系',
                                   'reason': 'r2'})
    assert code == 200 and out.get('duplicate') is True and not out.get('gated')
    assert len(_talent_rows(db)) == 1
