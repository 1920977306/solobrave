#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-1 块2：11-29 基线迁移 + 迁移后四档对拍。

默认 dry-run；--apply 才写 talent_field_marks。原基线 CSV/MD 永不改。
迁移纪律：已有新标记不覆盖；基线后变动但无字段来源=过期；无基线新行=过期。
"""
import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import field_marks as fm

FIELDS = ["douyin_id", "category", "main_category", "followers",
          "monthly_settlement", "average_price", "rating_score",
          "fulfillment_score", "total_gmv", "video_gpm", "live_gpm",
          "total_products", "total_shops", "level"]
TIERS = ("实测", "估算", "过期", "空", "野值")
BASELINE_AT = int(datetime(2026, 11, 29, 0, 50).timestamp() * 1000)


def empty(v, field):
    """与 11-29 基线同口径：NULL/空串；计数三字段的 0 是哨兵空。"""
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    if field in ("followers", "total_products", "total_shops"):
        return v == 0
    return False


def read_baseline(path):
    with open(path, encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.DictReader(fp))
    missing = set(FIELDS) - set(rows[0] if rows else {})
    if missing:
        raise ValueError(f"基线缺字段：{sorted(missing)}")
    return {r["id"]: r for r in rows}, rows


def _mark_for_row(row, baseline):
    """返回 (field, tier, source, at)；空值返回 None。已有标记由调用方先排除。"""
    tid = row["id"]
    base = baseline.get(tid)
    # 璐妈妈基线行是老大人工核验案；其余基线后触碰且无字段来源一律保守降档。
    baseline_still_valid = bool(base) and ((row["updated_at"] or 0) <= BASELINE_AT or tid == "tal_lumama")
    for field in FIELDS:
        value = row[field]
        if empty(value, field):
            yield field, None, None, None
            continue
        if not baseline_still_valid:
            source = "post_baseline_unverified" if base else "no_baseline_unverified"
            yield field, "过期", source, int(row["updated_at"] or BASELINE_AT)
            continue
        tier = base[field]
        source = "baseline_v1:" + (base.get("行证据类") or "unknown")
        if tier == "野值":
            tier, source = "过期", "baseline_v1:level_wild"
        if tier == "空":
            # 基线空、现值非空 = 基线后新增值；没有新字段证据就不能升级。
            tier, source = "过期", "baseline_v1:empty_but_current_value"
        yield field, tier, source, BASELINE_AT


def migrate(conn, baseline, apply=False):
    if apply:
        fm.ensure_marks_schema(conn)
    rows = conn.execute("SELECT * FROM talents ORDER BY id").fetchall()
    stats = Counter()
    for row in rows:
        for field, tier, source, at in _mark_for_row(row, baseline):
            if tier is None:
                stats["skipped_empty"] += 1
                continue
            exists = conn.execute(
                "SELECT 1 FROM talent_field_marks WHERE talent_id=? AND field=?",
                (row["id"], field)).fetchone()
            if exists:
                stats["preserved_existing"] += 1
                continue
            stats["written" if apply else "would_write"] += 1
            stats["tier_" + tier] += 1
            stats["source_" + source.split(":", 1)[0]] += 1
            if apply:
                fm.write_marks(conn, row["id"], [field], tier, source, at=at)
    if apply:
        conn.commit()
    stats["talents"] = len(rows)
    return dict(stats)


def current_matrix(conn):
    marks = {}
    for r in conn.execute("SELECT talent_id,field,tier,source,at FROM talent_field_marks"):
        marks.setdefault(r["talent_id"], {})[r["field"]] = r["tier"]
    matrix = []
    for row in conn.execute("SELECT * FROM talents ORDER BY id"):
        item = {"id": row["id"], "name": row["name"]}
        for field in FIELDS:
            value = row[field]
            if empty(value, field):
                item[field] = "空"
            elif field == "level" and not fm.level_ok(value):
                item[field] = "野值"
            else:
                # 有值但无来源记录 = 过期，绝不在报告层擅自升级。
                item[field] = marks.get(row["id"], {}).get(field, "过期")
        matrix.append(item)
    return matrix


def summarize(matrix):
    return {f: Counter(m[f] for m in matrix) for f in FIELDS}


def write_report(conn, baseline_rows, out_csv, out_md):
    matrix = current_matrix(conn)
    before = summarize(baseline_rows)
    after = summarize(matrix)
    with open(out_csv, "w", encoding="utf-8-sig", newline="") as fp:
        w = csv.writer(fp)
        w.writerow(["id", "name"] + FIELDS)
        for m in matrix:
            w.writerow([m["id"], m["name"]] + [m[f] for f in FIELDS])
    lines = [
        "# P0-1 字段可信度：基线迁移后对拍（2026-12-07）",
        "",
        "> 基线为 11-29 原 CSV（未改）；现态优先读 talent_field_marks，空值/野值由当前库值重判。",
        "> 「实测→过期」是基线后变动但无字段来源的保守降档，不代表平台值被改错。",
        "",
        f"- 基线人数：{len(baseline_rows)}；当前人数：{len(matrix)}",
        f"- 当前标记记录：{conn.execute('SELECT COUNT(*) FROM talent_field_marks').fetchone()[0]}",
        "- 表内每格：基线数量 → 当前数量。",
        "",
        "## 四档迁移对拍",
        "",
        "| 字段 | 实测 | 估算 | 过期 | 空 | 野值 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for field in FIELDS:
        cells = [f"{before[field].get(t, 0)} → {after[field].get(t, 0)}" for t in TIERS]
        lines.append(f"| {field} | " + " | ".join(cells) + " |")
    lines += ["", "## 当前四档合计", "", "| 档位 | 字段数（达人×14字段） |", "|---|---:|"]
    totals = Counter()
    for field in FIELDS:
        totals.update(after[field])
    for tier in TIERS:
        lines.append(f"| {tier} | {totals.get(tier, 0)} |")
    lines.append("")
    with open(out_md, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines))
    return {"rows": len(matrix), "totals": dict(totals), "csv": str(out_csv), "md": str(out_md)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", default=str(ROOT / "data/solobrave.db"))
    p.add_argument("--baseline", default=str(ROOT / "docs/p0-1-field-credibility-2026-11-29.csv"))
    p.add_argument("--apply", action="store_true", help="实际写入；默认只预演")
    p.add_argument("--report", action="store_true", help="生成迁移后 CSV/MD 对拍")
    p.add_argument("--out-prefix", default=str(ROOT / "docs/p0-1-field-credibility-marked-2026-12-07"))
    args = p.parse_args()
    baseline, baseline_rows = read_baseline(args.baseline)
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        result = {"mode": "apply" if args.apply else "dry-run", "migration": migrate(conn, baseline, args.apply)}
        if args.report:
            result["report"] = write_report(conn, baseline_rows, args.out_prefix + ".csv", args.out_prefix + ".md")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
