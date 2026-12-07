# -*- coding: utf-8 -*-
"""P0-1 基线迁移：证据口径、保守降档、幂等与现态对拍。"""
import sqlite3

import pytest

import field_marks as fm
from scripts import p0_1_field_marks_baseline as mig


def make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    numeric = {"followers", "total_products", "total_shops", "average_price", "rating_score",
               "fulfillment_score", "total_gmv", "video_gpm", "live_gpm"}
    cols = ", ".join(f"{f} {'INTEGER' if f in numeric else 'TEXT'}" for f in mig.FIELDS)
    conn.execute(f"CREATE TABLE talents (id TEXT PRIMARY KEY, name TEXT, updated_at INTEGER, {cols})")
    fm.ensure_marks_schema(conn)
    return conn


def add_talent(conn, tid="tal_x", updated_at=None, **values):
    row = {f: None for f in mig.FIELDS}
    row.update(values)
    conn.execute(
        f"INSERT INTO talents (id,name,updated_at,{','.join(mig.FIELDS)}) VALUES ({','.join('?' for _ in range(3 + len(mig.FIELDS)))})",
        (tid, tid, mig.BASELINE_AT - 1 if updated_at is None else updated_at) + tuple(row[f] for f in mig.FIELDS))
    conn.commit()


def baseline_row(tid="tal_x", **tiers):
    row = {"id": tid, "name": tid, "行证据类": "A扫描档案"}
    row.update({f: "空" for f in mig.FIELDS})
    row.update(tiers)
    return row


def test_baseline_import_and_idempotent():
    conn = make_conn()
    add_talent(conn, followers=122000, douyin_id="real_id")
    baseline = {"tal_x": baseline_row(followers="实测", douyin_id="实测")}
    first = mig.migrate(conn, {"tal_x": baseline["tal_x"]}, apply=True)
    assert first["written"] == 2
    marks = fm.read_marks(conn, "tal_x")
    assert marks["followers"]["tier"] == "实测"
    assert marks["followers"]["source"] == "baseline_v1:A扫描档案"
    assert marks["followers"]["at"] == mig.BASELINE_AT
    second = mig.migrate(conn, baseline, apply=True)
    assert second.get("written", 0) == 0
    assert second["preserved_existing"] == 2
    assert conn.execute("SELECT COUNT(*) FROM talent_field_marks").fetchone()[0] == 2


def test_post_baseline_without_field_source_is_stale_not_real():
    conn = make_conn()
    add_talent(conn, updated_at=mig.BASELINE_AT + 1000, followers=9000, douyin_id="new_value")
    baseline = {"tal_x": baseline_row(followers="实测", douyin_id="实测")}
    mig.migrate(conn, baseline, apply=True)
    marks = fm.read_marks(conn, "tal_x")
    assert marks["followers"]["tier"] == "过期"
    assert marks["followers"]["source"] == "post_baseline_unverified"


def test_existing_fresh_mark_never_overwritten_and_lumama_human_baseline_kept():
    conn = make_conn()
    add_talent(conn, updated_at=mig.BASELINE_AT + 1000, followers=122000, average_price=167.77)
    fm.write_marks(conn, "tal_x", ["followers"], "实测", "collect_overwrite", at=mig.BASELINE_AT + 2000)
    mig.migrate(conn, {"tal_x": baseline_row(followers="实测", average_price="实测")}, apply=True)
    marks = fm.read_marks(conn, "tal_x")
    assert marks["followers"]["source"] == "collect_overwrite"
    assert marks["average_price"]["tier"] == "过期"

    add_talent(conn, "tal_lumama", updated_at=mig.BASELINE_AT + 1000, followers=122000)
    mig.migrate(conn, {"tal_lumama": baseline_row("tal_lumama", 行证据类="H人工核验", followers="实测")}, apply=True)
    assert fm.read_marks(conn, "tal_lumama")["followers"]["tier"] == "实测"


def test_new_row_and_wild_level_fail_closed_then_report_current_values():
    conn = make_conn()
    add_talent(conn, "tal_new", updated_at=mig.BASELINE_AT + 1000, followers=8000, level="LV9")
    mig.migrate(conn, {}, apply=True)
    marks = fm.read_marks(conn, "tal_new")
    assert marks["followers"]["tier"] == "过期"
    assert marks["followers"]["source"] == "no_baseline_unverified"
    assert marks["level"]["tier"] == "过期"
    current = mig.current_matrix(conn)[0]
    assert current["followers"] == "过期"
    assert current["level"] == "野值"  # 展示/报告仍识别野值，不把过期标当成合法化
    assert current["category"] == "空"


def test_dry_run_writes_zero():
    conn = make_conn()
    add_talent(conn, followers=100)
    stats = mig.migrate(conn, {"tal_x": baseline_row(followers="实测")}, apply=False)
    assert stats["would_write"] == 1
    assert conn.execute("SELECT COUNT(*) FROM talent_field_marks").fetchone()[0] == 0
