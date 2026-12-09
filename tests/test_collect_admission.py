# -*- coding: utf-8 -*-
"""采集准入三闸守卫（老大 2026-12-09 指令）。"""
import time
import collect_admission as adm


def test_category_mismatch_rejected():
    ok, reasons = adm.gate(category='食品饮料', name='某人')
    assert not ok and any('类目' in r for r in reasons)


def test_wide_roots_accepted():
    for cat in ('鞋靴箱包', '服饰内衣', '鞋靴'):
        ok, _ = adm.gate(category=cat, name='某人')
        assert ok


def test_fans_floor_with_industry_exception():
    # 普通号 5000 粉 → 拦；产业带号 5000 粉 → 放
    ok1, r1 = adm.gate(name='潮流测评师Kev', followers=5000)
    ok2, _ = adm.gate(name='桑坡月姐鞋靴', followers=5000)
    assert not ok1 and any('粉丝' in x for x in r1)
    assert ok2


def test_stale_row_rejected():
    now = int(time.time() * 1000)
    ok, reasons = adm.gate(updated_at_ms=now - 91 * 86400 * 1000, now_ms=now)
    assert not ok and any('90' in r for r in reasons)


def test_missing_data_always_allowed():
    # 全空 = 未采集，放行（采集就是为了补缺口）
    ok, reasons = adm.gate(category='', followers=None, name='', updated_at_ms=None)
    assert ok and reasons == []
