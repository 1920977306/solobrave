"""credits 探针守卫（老大 2026-12-12 指令）。

事故背景：小拓积分 12-11 13:41 归零 → 12-11/12 三班 no_delivery 全挂三天，
而 /health 双锚照旧全绿 ——agent 没钱不启动浏览器，cookie 不刷新，
「登录态掉了」只是表象。本守卫锁三件事：
① 余额读取走真表，读不到/表缺失返回 None（探针宁缺不谎报）
② 低水位判定 = balance < 阈值（阈值本身不算低）
③ None 不判低（读不到 ≠ 没钱，别把读取故障写成余额告警）
"""
import sqlite3

import buyin_worker as bw


def _mk_db(tmp_path, balance):
    p = tmp_path / 't.db'
    conn = sqlite3.connect(str(p))
    conn.execute("CREATE TABLE credit_accounts (agent_id TEXT PRIMARY KEY, balance INTEGER)")
    conn.execute("INSERT INTO credit_accounts VALUES (?, ?)", (bw.SQUARE_DUTY_AGENT, balance))
    conn.commit()
    conn.close()
    return p


def test_balance_read(tmp_path):
    assert bw._read_credits_balance(_mk_db(tmp_path, 500)) == 500


def test_balance_zero_is_zero_not_none(tmp_path):
    """归零必须读得出 0 —— 12-12 事故的核心场景，探针若把 0 读成 None 等于再次漏报。"""
    assert bw._read_credits_balance(_mk_db(tmp_path, 0)) == 0


def test_missing_agent_returns_none(tmp_path):
    p = tmp_path / 't.db'
    conn = sqlite3.connect(str(p))
    conn.execute("CREATE TABLE credit_accounts (agent_id TEXT PRIMARY KEY, balance INTEGER)")
    conn.commit()
    conn.close()
    assert bw._read_credits_balance(p) is None


def test_missing_table_returns_none_not_crash(tmp_path):
    p = tmp_path / 'empty.db'
    sqlite3.connect(str(p)).close()
    assert bw._read_credits_balance(p) is None


def test_low_flag_math():
    assert bw._credits_low_flag(0) is True
    assert bw._credits_low_flag(bw.CREDITS_LOW_THRESHOLD - 1) is True
    # 阈值本身不算低（半开区间）
    assert bw._credits_low_flag(bw.CREDITS_LOW_THRESHOLD) is False
    assert bw._credits_low_flag(bw.CREDITS_LOW_THRESHOLD * 5) is False


def test_none_never_low():
    """读不到 ≠ 没钱：读取故障不能触发「低水位」告警（§242 定性：不谎报）。"""
    assert bw._credits_low_flag(None) is False
