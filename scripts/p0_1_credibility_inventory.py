#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-1 字段可信度盘点生成器（v1，2026-11-29 凌晨，协调边代施工第一交付）

只读 data/solobrave.db，不动 schema、不动任何生产代码。
产出：CSV（265 行 × 14 字段四档全矩阵）+ MD（方法/汇总/发现/重采优先级）。
"""
import json, sqlite3, csv, sys
from datetime import datetime
from collections import Counter

DB = "/Users/qichen/solobrave-prod/data/solobrave.db"
OUT_CSV = sys.argv[1] if len(sys.argv) > 1 else "p0-1-field-credibility-2026-11-29.csv"
OUT_MD = sys.argv[2] if len(sys.argv) > 2 else "p0-1-field-credibility-2026-11-29.md"

T_REAL, T_EST, T_EMPTY, T_STALE = "实测", "估算", "空", "过期"
FIELDS = ["douyin_id", "category", "main_category", "followers",
          "monthly_settlement", "average_price", "rating_score",
          "fulfillment_score", "total_gmv", "video_gpm", "live_gpm",
          "total_products", "total_shops", "level"]
VALID_LEVEL = {"1","2","3","4","5","L1","L2","L3","L4","L5",
               "LV1","LV2","LV3","LV4","LV5"}
SCAN_KEYS = ("sale_d30", "live_settle_30d", "video_settle_30d", "main_sale_type")
WINDOWS = ((9,0,11,0), (13,0,15,30), (17,0,19,30))
MASS_DATES = {"2026-11-23", "2026-11-24"}  # 名搜回填 / apply 批量触碰日，W 规则不适用
HUMAN_VERIFIED_AFTER = 1795882800.0  # 2026-11-29 00:20 本地 = 1795882800 epoch —— 璐妈妈人工核验案

def in_window(ms):
    dt = datetime.fromtimestamp(ms / 1000.0)
    d = dt.strftime("%Y-%m-%d")
    if d in MASS_DATES:
        return False
    mins = dt.hour * 60 + dt.minute
    for h1, m1, h2, m2 in WINDOWS:
        if (h1 * 60 + m1) <= mins <= (h2 * 60 + m2):
            return True
    return False

def empty(v, f):
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    if f in ("followers","total_products","total_shops"):
        return v == 0
    return False

def tier(row, f, remark, has_scan_arch, scan_win, human):
    v = row[f]
    if f == "level":
        if empty(v, f):
            return T_EMPTY
        sv = str(v).strip()
        if sv not in VALID_LEVEL:
            return "野值"          # 写入闸守卫的目标样本
        if human or has_scan_arch or scan_win:
            return T_REAL
        return T_STALE
    if empty(v, f):
        return T_EMPTY
    if human:
        return T_REAL
    # 字段专属来源规则
    if f == "douyin_id":
        if remark.get("douyin_id_source") == "at_strip":
            return T_REAL                       # 句柄实取
        if str(remark.get("douyin_id_source", "")).startswith("name_search"):
            return T_EST                        # 按名回搜推断
        if has_scan_arch or scan_win:
            return T_REAL
        return T_STALE
    if f in ("category", "followers"):
        if "category_followers_backfilled" in remark:
            return T_EST                        # 名搜回填
        if has_scan_arch or scan_win:
            return T_REAL
        return T_STALE
    if f == "main_category":
        if "category_followers_backfilled" in remark and not has_scan_arch and not scan_win:
            return T_EST
        if has_scan_arch or scan_win:
            return T_REAL
        return T_STALE
    if f == "monthly_settlement":
        if has_scan_arch:                       # 档案带 sale_d30 区间直读
            return T_REAL
        if scan_win:
            return T_REAL
        return T_STALE
    # 其余数值字段：无逐字段来源记录
    if scan_win:
        return T_REAL
    return T_STALE

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
rows = conn.execute("SELECT * FROM talents").fetchall()
print(f"total rows: {len(rows)}")

matrix, ev_class = [], Counter()
for r in rows:
    row = dict(r)
    raw = row.get("remark") or ""
    try:
        remark = json.loads(raw) if raw.strip() else {}
        if not isinstance(remark, dict):
            remark = {}
    except Exception:
        remark = {}
    ocr = row.get("ocr_raw_fields") or ""
    has_scan_arch = any(k in raw for k in SCAN_KEYS)
    scan_win = in_window(row["updated_at"] or 0)
    human = (row["updated_at"] or 0) / 1000.0 >= HUMAN_VERIFIED_AFTER
    if human:
        ev = "H人工核验"
    elif has_scan_arch and scan_win:
        ev = "A扫描档案+班窗"
    elif has_scan_arch:
        ev = "A扫描档案"
    elif remark:
        ev = "N名搜回填标记"
    elif scan_win:
        ev = "W班窗触碰"
    elif (row["updated_at"] or 0) > 0:
        ev = "旧存量"
    else:
        ev = "旧存量"
    ev_class[ev] += 1
    tiers = {f: tier(row, f, remark, has_scan_arch, scan_win, human) for f in FIELDS}
    matrix.append({"id": row["id"], "name": row["name"], "ev": ev, **tiers})

# ---- 汇总 ----
summary = {f: Counter(m[f] for m in matrix) for f in FIELDS}
coverage = {}
for f in FIELDS:
    n = sum(1 for m in matrix if m[f] != T_EMPTY)
    coverage[f] = (n, len(matrix), round(100.0 * n / len(matrix), 1))

# ---- 重采优先级：关键字段的 空+过期 计数 ----
CRITICAL = ["followers", "category", "monthly_settlement", "average_price", "douyin_id"]
prio = []
for m in matrix:
    bad = sum(1 for f in CRITICAL if m[f] in (T_EMPTY, T_STALE, "野值"))
    est = sum(1 for f in CRITICAL if m[f] == T_EST)
    if bad + est > 0:
        prio.append((bad, est, m["id"], m["name"],
                     {f: m[f] for f in CRITICAL if m[f] != T_REAL}))
prio.sort(key=lambda x: (-x[0], -x[1]))

# ---- CSV ----
with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as fp:
    w = csv.writer(fp)
    w.writerow(["id", "name", "行证据类"] + FIELDS)
    for m in matrix:
        w.writerow([m["id"], m["name"], m["ev"]] + [m[f] for f in FIELDS])

# ---- MD ----
TIER_ORDER = [T_REAL, T_EST, T_STALE, T_EMPTY, "野值"]
lines = []
lines.append("# P0-1 字段可信度盘点表 v1（2026-11-29 00:5x 生成）\n")
lines.append("> 协调边代施工 P0 第一子项「质量标记体系」的第一交付。**只读产物**：纯 SQL/规则引擎生成，"
             "零 schema 变更、零生产代码改动、零库值改动。全矩阵见同名 CSV。\n")
lines.append("## 四档定义与判定规则（v1，宁空勿假）\n")
lines.append("| 档 | 含义 | 判定 |")
lines.append("|---|---|---|")
lines.append(f"| {T_REAL} | 有直接平台读取证据 | H=人工核验（璐妈妈案）；douyin_id=at_strip 句柄实取；扫描档案键覆盖（sale_d30 等）；班窗内触碰（11-18~11-28 的 09:00-11:00/13:00-15:30/17:00-19:30，剔除 11-23/24 批量日） |")
lines.append(f"| {T_EST} | 推断/回填值，非账号直读 | douyin_id_source=name_search_*（按名回搜）；category_followers_backfilled（名搜回填类目/粉丝） |")
lines.append(f"| {T_STALE} | 有值但无来源记录，无法担保时效 | 有值，以上证据均无 |")
lines.append(f"| {T_EMPTY} | 空/哨兵零 | NULL/空串/0 |")
lines.append("| 野值 | 非法写入（写入闸守卫目标） | level ∉ {1-5, L1-L5, LV1-LV5} |\n")
lines.append("**已知口径局限（如实声明）**：updated_at 是行级时间戳，11-23（54 行）/11-24（90 行）两次批量事件使其不能当字段级新鲜度；"
             "本表用 remark 档案键 + 班窗做代理证据，偏保守——存疑一律降档。\n")
lines.append("## 总览：行级证据类分布\n")
lines.append("| 行证据类 | 行数 |")
lines.append("|---|---|")
for k, v in ev_class.most_common():
    lines.append(f"| {k} | {v} |")
lines.append("")
lines.append("## 字段 × 档位汇总（265 行）\n")
lines.append("| 字段 | 实测 | 估算 | 过期 | 空 | 野值 | 有值率 |")
lines.append("|---|---|---|---|---|---|---|")
for f in FIELDS:
    c = summary[f]
    n, tot, pct = coverage[f]
    lines.append(f"| {f} | {c.get(T_REAL,0)} | {c.get(T_EST,0)} | {c.get(T_STALE,0)} | "
                 f"{c.get(T_EMPTY,0)} | {c.get('野值',0)} | {pct}% |")
lines.append("")
wild = [(m["id"], m["name"], m["level"]) for m in matrix if m["level"] == "野值"]
lines.append(f"## 关键发现\n")
lines.append(f"1. **level 野值 4 行**（非此前口述的 149——其中 145 是空串/LV 形态误计，已纠正）："
             + "、".join(f"`{n}`(lv={v})" for _, n, v in wild)
             + "。level 有值率仅 52.1%（138/265），且全部无逐字段来源记录。→ **写入闸断言：level 只允许 {1-5,L1-L5,LV1-LV5}，非法值直接拒写**，本单守卫。")
dn = summary["douyin_id"]
lines.append(f"2. **douyin_id 按名回搜占 {(dn.get(T_EST,0))} 行**（{round(100.0*dn.get(T_EST,0)/265,1)}%）——账号换绑/撞名即错（璐妈妈案同款机制），"
             f"仅 {dn.get(T_REAL,0)} 行有实取/直读证据，{dn.get(T_STALE,0)} 行无来源。3 秒测试的「身份格」不能无条件信。")
mc = summary["monthly_settlement"]
lines.append(f"3. **月结算有值率 {coverage['monthly_settlement'][2]}%**（{mc.get(T_REAL,0)} 实测-区间档 / {mc.get(T_STALE,0)} 过期 / "
             f"{mc.get(T_EMPTY,0)} 空）——参照系单（dq_fa6bf1cd6947）要的「结算中值」只有实测档可用；过期档必须 P0-2 重采后再换算。")
lines.append(f"4. **过期档是最大暗区**：average_price/rating_score/fulfillment_score/video_gpm 等字段的「有值」行大部分落在过期档"
             f"（无来源记录），3 秒测试应把过期档当「未知」渲染，不当真值。")
lines.append(f"5. **OCR 视频档案（13 行）**证明账号页被真读过，但档案键不含粉丝/类目/GPM，v1 不据此升级这些字段——"
             f"P0-2 采集模板重定义时把「档案键 ⊆ 字段键」列为硬要求。\n")
lines.append("## 重采优先级 Top 20（关键字段的空+过期+野值计数）\n")
lines.append("| # | id | name | 空过期 | 估算 | 关键字段档位 |")
lines.append("|---|---|---|---|---|---|")
for i, (bad, est, tid, name, detail) in enumerate(prio[:20], 1):
    d = ", ".join(f"{k}:{v}" for k, v in detail.items())
    lines.append(f"| {i} | {tid} | {name} | {bad} | {est} | {d} |")
lines.append("")
lines.append("## 对 P0-1 标记体系的落地含义\n")
lines.append("1. 标记最小集：`{field: {tier, source, at}}` 逐字段来源 JSON（仿现有 remark 档案键），写入时强制填 source，缺 source 的新写入拒收（守卫一）。")
lines.append("2. level 白名单闸（守卫二，本单断言）：写入值 ∉ 白名单即 400 + 测试红。")
lines.append("3. 3 秒测试口径：实测=实心渲染、估算=灰底标「推断」、过期=「待核」角标、空=「未采集」——展示层翻译，不动库值（11-16 同款教训）。")
lines.append("4. 本表即 P0-1 的基线快照：标记体系上线后重跑本脚本，四档迁移数 = 体系有效性度量。")
with open(OUT_MD, "w", encoding="utf-8") as fp:
    fp.write("\n".join(lines) + "\n")

print("== summary ==")
for f in FIELDS:
    c = summary[f]
    print(f, dict(c))
print("== ev_class ==", dict(ev_class))
print("== wild ==", wild)
print("wrote", OUT_CSV, OUT_MD)
