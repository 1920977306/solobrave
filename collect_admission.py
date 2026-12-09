# -*- coding: utf-8 -*-
"""采集准入三闸（老大 2026-12-09 指令）：类目（宽口径）/ 粉丝（含产业带例外）/ 90 天内更新。

只在「有正面证据表明不满足」时拦截——字段缺失一律放行（采集的存在意义就是补缺口）。
纯函数，worker 采集执行入口与测试共用同一判定。
"""
import re

CAT_ROOTS = ('鞋靴箱包', '鞋靴', '服饰内衣')
INDUSTRY_RE = re.compile(r'箱包|鞋靴|皮具|服饰')
FANS_MIN = 10000
FANS_MIN_INDUSTRY = 3000
STALE_DAYS = 90

GATE_VERSION = 'admission-v1-20261209'


def gate(category='', followers=None, name='', updated_at_ms=None, now_ms=None):
    """返回 (ok, reasons)。reasons 为拦截原因列表；空 = 放行。

    category:   库内类目值（空 = 未采集，放行）
    followers:  粉丝数（None = 未采集，放行）
    name:       昵称（判产业带特征词，决定粉丝放宽线）
    updated_at_ms / now_ms: 行时间戳（缺任一则不校时效）
    """
    reasons = []
    cat = str(category or '').strip()
    if cat and not any(root in cat for root in CAT_ROOTS):
        reasons.append(f'类目「{cat}」不在宽口径（鞋靴箱包/服饰内衣）')
    if followers is not None:
        try:
            f = float(str(followers).replace(',', ''))
        except (TypeError, ValueError):
            f = None
        if f is not None:
            floor = FANS_MIN_INDUSTRY if INDUSTRY_RE.search(str(name or '')) else FANS_MIN
            if f < floor:
                reasons.append(f'粉丝 {int(f)} 低于准入线 {floor}')
    if updated_at_ms and now_ms:
        age_ms = now_ms - updated_at_ms
        if age_ms > STALE_DAYS * 86400 * 1000:
            reasons.append(f'超 {STALE_DAYS} 天未更新')
    return (not reasons, reasons)
