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
