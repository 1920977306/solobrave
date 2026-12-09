"""达人库准入闸 + 分层谓词（2026-12-09，老大拍板口径）

单一真源：server.py POST 闸与 tools/talent_gating_sweep.py 分层共用本模块，
口径改了只改这里。

口径（老大 12-09 拍板，理由见交接单）：
1. 类目宽口径：category 含「鞋靴箱包」或「服饰内衣」（抖音类目树父子关系，
   达人挂父类但实际卖鞋很常见，严格口径 = 用平台分类习惯惩罚达人）。
2. 粉丝线 1万；产业带达人（昵称含特征词）放宽到 3000，**必须有带货证据**
   （商品数>0 或 GMV/月结算>0），无证据不放宽。
3. 活跃闸：data_period 结束日期距今 ≤90 天（POST 时无该字段则放行，
   交由分层 sweep 判 C）。

判类（分层 sweep 用）：
- A 达标：五条全实测且全过（商品数≥10 / 店铺数≥3 有实测的才算实测面）
- B 不达标：任一条有实测数据证明不满足
- C 数据不足：无证明不满足，但关键字段缺实测
"""
import re

try:
    from talent_merchant import is_merchant_name as _is_merchant_name
except Exception:
    _is_merchant_name = None

# 产业带特征词（昵称匹配，形态学 v1——只抓自曝型，宁漏勿错）
INDUSTRY_WORDS = ('箱包', '鞋靴', '皮具', '服饰', '女鞋', '男鞋', '鞋', '靴', '箱', '包')

# 类目宽口径匹配词
CATEGORY_MATCH_WORDS = ('鞋靴箱包', '服饰内衣')

FANS_THRESHOLD = 10000
INDUSTRY_FANS_THRESHOLD = 3000
PRODUCTS_THRESHOLD = 10
SHOPS_THRESHOLD = 3
ACTIVITY_DAYS = 90


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def is_industry_belt(name):
    """昵称产业带特征词命中（自曝型）。"""
    return bool(name) and any(w in str(name) for w in INDUSTRY_WORDS)


def has_sales_evidence(row):
    """带货证据：商品数>0 或 GMV/月结算>0（放宽粉丝线的必要条件）。"""
    return (max(_num(row.get('product_count')), _num(row.get('feishu_product_count'))) > 0
            or _num(row.get('total_gmv')) > 0
            or _num(row.get('coop_gmv')) > 0
            or _num(row.get('monthly_settlement')) > 0)


def category_match(category):
    """宽口径类目匹配。空类目返回 None（未知，不判失败）。"""
    if not category:
        return None
    return any(w in str(category) for w in CATEGORY_MATCH_WORDS)


def fans_threshold_for(name, evidence):
    """该达人适用的粉丝线：产业带+证据 → 3000，否则 1万。"""
    if is_industry_belt(name) and evidence:
        return INDUSTRY_FANS_THRESHOLD
    return FANS_THRESHOLD


def check_post_gates(row, now_ms=None):
    """POST /api/talents 入库闸。返回 (允许, 拒绝原因)。

    只判「有实测数据且证明不满足」的——字段缺失放行，交由分层 sweep 判 C
    （增量里缺类目的会在 sweep 里现形，不在入库时误杀）。
    三条：类目正不匹配 / 粉丝低于适用线 / data_period 结束超 90 天。
    """
    import time
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    cat = category_match(row.get('category'))
    if cat is False:
        return (False, f'准入闸：类目[{row.get("category")}]不在业务范围'
                       f'（鞋靴箱包/服饰内衣），不予入库（12-09 拍板口径）')
    # 商家号硬闸（复用 talent_merchant 谓词，dq_36f8a1236e79 形态学口径，
    # 11-23 实证 10/10 全中 0 误伤；与五条准入正交——公司/工厂号五条可能全过，但无合作价值）
    if _is_merchant_name is not None and _is_merchant_name(row.get('name')):
        return (False, '准入闸：商家号（公司/工厂/店铺形态昵称）不予入库'
                       '（dq_36f8a1236e79 口径）')
    fo = _num(row.get('followers'))
    if fo > 0:
        thr = fans_threshold_for(row.get('name'), has_sales_evidence(row))
        if fo < thr:
            tag = '产业带放宽' if thr == INDUSTRY_FANS_THRESHOLD else '常规线'
            return (False, f'准入闸：粉丝{int(fo)}低于{tag}{thr}，不予入库'
                           f'（12-09 拍板口径）')
    dp = str(row.get('data_period') or '')
    m = re.search(r'~\s*(\d{4})[/-](\d{2})[/-](\d{2})', dp)
    if m:
        try:
            import datetime as _dt
            end = _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            age_days = (now_ms / 1000 - end.timestamp()) / 86400
            if age_days > ACTIVITY_DAYS:
                return (False, f'准入闸：数据窗口结束于{end:%Y-%m-%d}，'
                               f'超{ACTIVITY_DAYS}天无活跃，不予入库（12-09 拍板口径）')
        except (ValueError, OverflowError):
            pass
    return (True, None)


def classify(row, now_ms=None):
    """单达人三分类。返回 (类别, 旗面list, 缺失list, 明细dict)。

    类别：'A' 达标 / 'B' 不达标 / 'C' 数据不足
    """
    import time
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    fails, missing = [], []
    # 商家号硬判 B（与准入闸同口径；分层必须覆盖存量复活路径）
    if _is_merchant_name is not None and _is_merchant_name(row.get('name')):
        fails.append('商家号（无达人合作价值）')
    best_pc = max(_num(row.get('product_count')), _num(row.get('feishu_product_count')))
    if best_pc > 0:
        if best_pc < PRODUCTS_THRESHOLD:
            fails.append(f'商品数{int(best_pc)}<{PRODUCTS_THRESHOLD}')
    else:
        missing.append('商品数')
    best_ts = max(_num(row.get('total_shops')), _num(row.get('feishu_shops')))
    if best_ts > 0:
        if best_ts < SHOPS_THRESHOLD:
            fails.append(f'店铺数{int(best_ts)}<{SHOPS_THRESHOLD}')
    else:
        missing.append('店铺数')
    fo = _num(row.get('followers'))
    if fo > 0:
        thr = fans_threshold_for(row.get('name'), has_sales_evidence(row))
        if fo < thr:
            fails.append(f'粉丝{int(fo)}<{int(thr)}')
    else:
        missing.append('粉丝')
    cat = category_match(row.get('category'))
    if cat is False:
        fails.append('类目不匹配')
    elif cat is None:
        missing.append('类目')
    # 活跃：老大 12-09 拍板「现在用记录时间戳代理够用，A′ 落地后再换真活跃度」。
    # updated_at 为毫秒时间戳；>90 天 = 无活跃证据 → 只进缺失（C），不因它判 B。
    upd = _num(row.get('updated_at'))
    if upd > 0 and (now_ms - upd) / 86400000 > ACTIVITY_DAYS:
        missing.append('活跃>90天未更新')
    if fails:
        return ('B', fails, missing, {'fans': fo, 'products': best_pc, 'shops': best_ts})
    if missing:
        return ('C', fails, missing, {'fans': fo, 'products': best_pc, 'shops': best_ts})
    return ('A', fails, missing, {'fans': fo, 'products': best_pc, 'shops': best_ts})


STATUS_BY_CLASS = {'A': 'active', 'B': 'archived', 'C': 'pending_verify'}
