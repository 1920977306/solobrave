# -*- coding: utf-8 -*-
"""达人准入闸 + 分层谓词测试（2026-12-09 拍板口径）。

口径单一真源 tools/talent_gates.py；本测试锁口径行为，改口径必须先改这里。
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tools'))
import talent_gates as tg

NOW = int(time.time() * 1000)
FRESH = NOW - 10 * 86400000   # 10 天前更新


def _row(**kw):
    base = {'name': '测试达人', 'category': '鞋靴箱包', 'followers': 20000,
            'product_count': 20, 'total_shops': 5, 'updated_at': FRESH}
    base.update(kw)
    return base


# ── 类目宽口径 ──

def test_category_wide_match():
    assert tg.category_match('鞋靴箱包') is True
    assert tg.category_match('服饰内衣') is True               # 宽口径：父类算匹配
    assert tg.category_match('服饰内衣/个护家清') is True       # 混合类目含即匹配
    assert tg.category_match('智能家居') is False
    assert tg.category_match('') is None                       # 未知 ≠ 失败
    assert tg.category_match(None) is None


# ── 产业带粉丝放宽 ──

def test_industry_belt_words():
    assert tg.is_industry_belt('桑坡月姐鞋靴')
    assert tg.is_industry_belt('明赫箱包6')
    assert tg.is_industry_belt('杨靠谱箱包')
    assert not tg.is_industry_belt('仙女不是先生')
    assert not tg.is_industry_belt('')


def test_fans_threshold_industry_needs_evidence():
    # 产业带 + 有带货证据 → 3000 线
    assert tg.fans_threshold_for('桑坡月姐鞋靴', True) == 3000
    # 产业带 + 无证据 → 不放宽，仍 1万（老大拍板：无证据不放宽）
    assert tg.fans_threshold_for('桑坡月姐鞋靴', False) == 10000
    # 非产业带 → 1万
    assert tg.fans_threshold_for('璐妈妈', True) == 10000


def test_has_sales_evidence():
    assert tg.has_sales_evidence({'product_count': 1})
    assert tg.has_sales_evidence({'total_gmv': 100})
    assert tg.has_sales_evidence({'monthly_settlement': 50})
    assert not tg.has_sales_evidence({'product_count': 0, 'total_gmv': 0})


# ── POST 准入闸 ──

def test_gate_rejects_category_mismatch():
    ok, why = tg.check_post_gates(_row(category='智能家居'), NOW)
    assert not ok and '类目' in why


def test_gate_rejects_fans_below_line():
    ok, why = tg.check_post_gates(_row(followers=5000), NOW)
    assert not ok and '粉丝' in why and '10000' in why


def test_gate_industry_with_evidence_passes_below_10k():
    ok, _ = tg.check_post_gates(_row(name='杨靠谱箱包', followers=5000,
                                     product_count=15), NOW)
    assert ok


def test_gate_industry_without_evidence_rejected_below_10k():
    ok, why = tg.check_post_gates(_row(name='杨靠谱箱包', followers=5000,
                                       product_count=0, total_gmv=0), NOW)
    assert not ok and '10000' in why  # 无证据不放宽


def test_gate_rejects_merchant_name():
    # 商家号硬闸：合法类目+高粉也拒（复用 talent_merchant 词表）
    ok, why = tg.check_post_gates(_row(name='海贸箱包有限公司', followers=1540000,
                                       category='鞋靴箱包', product_count=50,
                                       total_shops=10), NOW)
    assert not ok and '商家' in why


def test_gate_industry_word_not_merchant_false_positive():
    # 回归：产业带词「包」与商家词表无交集，真达人不被误杀
    ok, why = tg.check_post_gates(_row(name='杨靠谱箱包', followers=5000,
                                       product_count=15), NOW)
    assert ok, why


def test_gate_missing_fields_pass_to_sweep():
    # 字段缺失 = 放行，由分层 sweep 判 C（不误杀）
    ok, _ = tg.check_post_gates({'name': '新人', 'category': '', 'followers': 0}, NOW)
    assert ok


def test_gate_rejects_stale_data_period():
    ok, why = tg.check_post_gates(_row(data_period='2025/01/01~2025/06/01'), NOW)
    assert not ok and '90' in why


def test_gate_fresh_data_period_passes():
    end = time.strftime('%Y/%m/%d', time.localtime(NOW / 1000 - 30 * 86400))
    ok, _ = tg.check_post_gates(_row(data_period=f'2026/10/01~{end}'), NOW)
    assert ok


# ── 三分类 ──

def test_classify_A_all_measured_pass():
    cls, fails, missing, _ = tg.classify(_row(), NOW)
    assert cls == 'A' and not fails and not missing


def test_classify_B_proven_fail():
    cls, fails, missing, _ = tg.classify(_row(followers=3000), NOW)
    assert cls == 'B' and any('粉丝' in f for f in fails)


def test_classify_B_category_mismatch():
    cls, fails, _, _ = tg.classify(_row(category='美妆'), NOW)
    assert cls == 'B' and any('类目' in f for f in fails)


def test_classify_C_insufficient_data():
    row = _row(product_count=0, total_shops=0)  # 商品数/店铺数无实测
    cls, fails, missing, _ = tg.classify(row, NOW)
    assert cls == 'C' and not fails and '商品数' in missing and '店铺数' in missing


def test_classify_status_mapping():
    assert tg.STATUS_BY_CLASS == {'A': 'active', 'B': 'archived', 'C': 'pending_verify'}


def test_classify_merchant_is_B_even_with_full_data():
    # 商家号：五条全过也判 B（无达人合作价值，海贸 154 万粉实证场景）
    cls, fails, _, _ = tg.classify(_row(name='海贸箱包有限公司', followers=1540000,
                                        category='鞋靴箱包', product_count=50,
                                        total_shops=10), NOW)
    assert cls == 'B' and any('商家号' in f for f in fails)
