# -*- coding: utf-8 -*-
"""只补空 PUT 必须保留 SQLite 原始旧值，且控制通道只对管理员开放。"""
import copy
import importlib.util
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('solobrave_server_preserve_raw', ROOT / 'solobrave-server.py')
srv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(srv)


class FakeHandler:
    def __init__(self, body):
        self.body = body
        self.headers = {}
        self.client_address = ('127.0.0.1', 0)
        self.responses = []

    def _read_body(self):
        return copy.deepcopy(self.body)

    def _require_module_permission(self, auth, module):
        return True

    def _send_json(self, status, payload):
        self.responses.append((status, payload))

    def _send_json_error(self, status, message):
        self.responses.append((status, {'error': message}))


@pytest.fixture()
def talent_db(tmp_path, monkeypatch):
    path = tmp_path / 'preserve.db'

    def connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    integer_columns = {'followers', 'updated_at', 'created_at', 'cooperation_days'}
    columns = ', '.join(
        f'"{name}" INTEGER' if name in integer_columns else f'"{name}" TEXT'
        for name in srv._TALENT_SYNC_COLUMNS
    )
    conn.execute(f'CREATE TABLE talents ({columns})')
    conn.execute(
        'INSERT INTO talents (id, name, cooperation_status, followers, updated_at) VALUES (?,?,?,?,?)',
        ('tal_preserve', '原始状态达人', '不合作', 0, 1),
    )
    conn.execute(
        'CREATE TABLE talent_field_history ('
        'talent_id TEXT, field TEXT, old_value TEXT, new_value TEXT, source TEXT, changed_at INTEGER)'
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(srv, '_db_conn', connect)
    monkeypatch.setattr(srv, '_check_agent_role_write_scope', lambda *args: None)
    monkeypatch.setattr(srv, '_check_talent_write_permission', lambda *args: None)
    monkeypatch.setattr(srv._field_marks, 'write_marks', lambda *args, **kwargs: None)
    return path


def install_auth(monkeypatch, is_admin=True):
    monkeypatch.setattr(
        srv, '_authenticate',
        lambda *args: SimpleNamespace(is_authenticated=True, is_admin=is_admin),
    )


def read_row(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        'SELECT cooperation_status, followers FROM talents WHERE id = ?', ('tal_preserve',)
    ).fetchone()
    conn.close()
    return dict(row)


def run_put(body):
    handler = FakeHandler(body)
    srv.SoloBraveHandler._handle_put_talent(handler, 'tal_preserve')
    return handler.responses[-1]


def test_fill_empty_preserves_raw_cooperation_status(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    status, _ = run_put({'followers': 3067, '__preserve_raw_existing': True})
    assert status == 200
    assert read_row(talent_db) == {'cooperation_status': '不合作', 'followers': 3067}


def test_default_collect_overwrite_behavior_unchanged(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    status, _ = run_put({'followers': 3067, '__overwrite_mode': 'collect'})
    assert status == 200
    # 不携带 preserve 时维持既有整行归一化行为；新守卫只作用于显式只补空单。
    assert read_row(talent_db) == {'cooperation_status': 'available', 'followers': 3067}


def test_non_admin_cannot_use_preserve_channel(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=False)
    status, payload = run_put({'followers': 3067, '__preserve_raw_existing': True})
    assert status == 403
    assert '仅管理员可用' in payload['error']
    assert read_row(talent_db) == {'cooperation_status': '不合作', 'followers': 0}


def test_preserve_and_overwrite_are_mutually_exclusive(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    status, payload = run_put({
        'followers': 3067,
        '__preserve_raw_existing': True,
        '__overwrite_mode': 'collect',
    })
    assert status == 400
    assert '只能用于只补空模式' in payload['error']
    assert read_row(talent_db) == {'cooperation_status': '不合作', 'followers': 0}


def set_followers(path, value):
    conn = sqlite3.connect(path)
    conn.execute('UPDATE talents SET followers = ? WHERE id = ?', (value, 'tal_preserve'))
    conn.commit()
    conn.close()


def history(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute(
        "SELECT field, old_value, new_value, source FROM talent_field_history WHERE talent_id = 'tal_preserve'")]
    conn.close()
    return rows


@pytest.mark.parametrize('old,new', [(3047, 3035), (4135, 4215)])
def test_followers_within_twenty_percent_updates_with_history(talent_db, monkeypatch, old, new):
    install_auth(monkeypatch, is_admin=True)
    set_followers(talent_db, old)
    status, payload = run_put({'followers': new, '__preserve_raw_existing': True})
    assert status == 200
    assert read_row(talent_db)['followers'] == new
    assert 'needs_manual_review' not in payload
    rows = history(talent_db)
    assert len(rows) == 1
    assert rows[0]['field'] == 'followers'
    assert rows[0]['old_value'] == str(old)
    assert rows[0]['new_value'] == str(new)


def test_followers_large_drift_keeps_old_and_requests_manual_review(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_followers(talent_db, 4421)
    status, payload = run_put({
        'followers': 11320, 'category': '服饰内衣', '__preserve_raw_existing': True,
    })
    assert status == 200
    assert read_row(talent_db)['followers'] == 4421
    assert payload['needs_manual_review']['field'] == 'followers'
    assert payload['needs_manual_review']['action'] == 'manual_review'
    assert history(talent_db) == []
    # 字段级拦截：粉丝待核不妨碍其他空字段补齐。
    assert payload['category'] == '服饰内衣'


def test_followers_exact_twenty_percent_boundary_is_allowed(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_followers(talent_db, 1000)
    status, _ = run_put({'followers': 1200, '__preserve_raw_existing': True})
    assert status == 200
    assert read_row(talent_db)['followers'] == 1200


def set_identity_and_category(path, douyin_id='dapeishi_w', name='搭配师W', category='服饰内衣'):
    conn = sqlite3.connect(path)
    conn.execute(
        'UPDATE talents SET douyin_id = ?, name = ?, category = ? WHERE id = ?',
        (douyin_id, name, category, 'tal_preserve'))
    conn.commit()
    conn.close()


def read_identity_fields(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        'SELECT name, douyin_id, category, cooperation_status FROM talents WHERE id = ?',
        ('tal_preserve',)).fetchone()
    conn.close()
    return dict(row)


def test_verified_same_id_rename_updates_only_name_and_keeps_history(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_identity_and_category(talent_db)
    status, payload = run_put({
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w',
        'category': '新类目不应覆盖', 'city': '杭州',
        '__preserve_raw_existing': True, '__rename_verified': True,
    })
    assert status == 200
    assert read_identity_fields(talent_db) == {
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w',
        'category': '服饰内衣', 'cooperation_status': '不合作',
    }
    assert payload['city'] == '杭州'
    rows = history(talent_db)
    assert len(rows) == 1
    assert rows[0]['field'] == 'name'
    assert rows[0]['old_value'] == '"搭配师W"'
    assert rows[0]['new_value'] == '"DAP女鞋姐妹团"'
    assert rows[0]['source'] == 'verified_rename'


def test_rename_marker_with_different_id_is_rejected(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_identity_and_category(talent_db)
    status, payload = run_put({
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'another_account',
        '__preserve_raw_existing': True, '__rename_verified': True,
    })
    assert status == 403
    assert '旧抖音号' in payload['error']
    assert read_identity_fields(talent_db)['name'] == '搭配师W'
    assert history(talent_db) == []


def test_rename_marker_with_empty_db_id_is_rejected(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_identity_and_category(talent_db, douyin_id='')
    status, payload = run_put({
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w',
        '__preserve_raw_existing': True, '__rename_verified': True,
    })
    assert status == 403
    assert '非空且一致' in payload['error']
    assert read_identity_fields(talent_db)['name'] == '搭配师W'


def test_non_admin_cannot_use_rename_marker(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=False)
    set_identity_and_category(talent_db)
    status, _ = run_put({
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w',
        '__preserve_raw_existing': True, '__rename_verified': True,
    })
    assert status == 403
    assert read_identity_fields(talent_db)['name'] == '搭配师W'


def test_rename_marker_requires_preserve_channel(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_identity_and_category(talent_db)
    status, payload = run_put({
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w',
        '__rename_verified': True,
    })
    assert status == 400
    assert '只能与只补空模式' in payload['error']
    assert read_identity_fields(talent_db)['name'] == '搭配师W'


def test_same_id_without_rename_marker_still_preserves_old_name(talent_db, monkeypatch):
    install_auth(monkeypatch, is_admin=True)
    set_identity_and_category(talent_db)
    status, _ = run_put({
        'name': 'DAP女鞋姐妹团', 'douyin_id': 'dapeishi_w',
        '__preserve_raw_existing': True,
    })
    assert status == 200
    assert read_identity_fields(talent_db)['name'] == '搭配师W'
    assert history(talent_db) == []
