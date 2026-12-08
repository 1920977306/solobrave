#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-2 灰层达人补采：只补空/同值核验，旧值零覆盖，5 人一组控速。"""
import argparse
import collections
import json
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import field_marks  # noqa: E402
import talent_verdict as verdict  # noqa: E402

DB = ROOT / 'data' / 'solobrave.db'
ARCHIVES = ROOT / 'data' / 'buyin_browser' / 'archives'
WORKER = 'http://127.0.0.1:8095'
PHASES = {
    'pilot': {'only_category', 'only_followers'},
    'multiple': {'multiple'},
}
RISK_RE = re.compile(
    r'SquareRiskBlocked|验证码|滑块|频控|风控|当前环境存在风险|安全验证|'
    r'10001010A|异常|rate.?limit|too many', re.I)


def http_json(url, payload=None, timeout=15):
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method='POST' if data else 'GET',
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def connect(readonly=True):
    if readonly:
        conn = sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=10)
    else:
        conn = sqlite3.connect(str(DB), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def load_rows():
    conn = connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM talents WHERE tier='prospect' ORDER BY created_at, id").fetchall()]
        verdict.attach_list_verdicts(conn, rows)
        return rows
    finally:
        conn.close()


def targets(rows, phase):
    return [r for r in rows if r.get('contact_verdict', {}).get('key') == 'gray'
            and r.get('contact_verdict', {}).get('gray_kind') in PHASES[phase]]


def dist(rows):
    counts = collections.Counter(r['contact_verdict']['key'] for r in rows)
    gray = collections.Counter(r['contact_verdict'].get('gray_kind') or ''
                               for r in rows if r['contact_verdict']['key'] == 'gray')
    return {'green': counts['green'], 'yellow': counts['yellow'],
            'gray': counts['gray'], 'red': counts['red'],
            'gray_kinds': dict(gray)}


def require_login():
    health = http_json(WORKER + '/health')
    if not health.get('logged_in'):
        raise RuntimeError('需要登录')
    return health


def snapshot(talent_id):
    conn = connect()
    try:
        row = conn.execute('SELECT * FROM talents WHERE id=?', (talent_id,)).fetchone()
        if not row:
            raise RuntimeError(f'达人不存在: {talent_id}')
        marks = field_marks.read_marks(conn, talent_id)
        return dict(row), marks
    finally:
        conn.close()


def archive_fields(collect_id):
    for path in ARCHIVES.glob('daren_*.json'):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if data.get('collect_id') == collect_id:
                return data.get('fields') or {}, str(path)
        except (OSError, ValueError):
            continue
    return {}, ''


def is_empty_value(value):
    """与服务端只补空口径一致：数值零及其字符串形态都算空哨兵，不是真实旧值。"""
    if value is None or value == '' or value == 0 or value in ({}, [], '{}', '[]'):
        return True
    if isinstance(value, str):
        try:
            return float(value.strip()) == 0
        except (TypeError, ValueError):
            return False
    return False


def same_value(field, db_value, collected):
    if field == 'followers':
        return verdict._followers_number(db_value) == verdict._followers_number(collected)
    return str(db_value or '').strip() == str(collected or '').strip()


def followers_drift_ratio(old_value, new_value):
    old = verdict._followers_number(old_value)
    new = verdict._followers_number(new_value)
    if old <= 0 or new <= 0:
        return None
    return abs(new - old) / old


def verify_result(target, before, started_ms, collect_id):
    after, marks = snapshot(target['id'])
    collected, archive = archive_fields(collect_id)
    overwritten = []
    drift_updated = []
    for field, old in before.items():
        if field == 'updated_at' or is_empty_value(old) or after.get(field) == old:
            continue
        if field == 'followers':
            ratio = followers_drift_ratio(old, after.get(field))
            if (ratio is not None and ratio <= 0.20
                    and same_value(field, after.get(field), collected.get(field))):
                drift_updated.append(field)
                continue
        overwritten.append({'field': field, 'old': old, 'new': after.get(field)})
    if overwritten:
        return False, f'发现旧值覆盖，已停止: {overwritten}', after, marks

    old_followers = before.get('followers')
    collected_followers = collected.get('followers')
    followers_ratio = followers_drift_ratio(old_followers, collected_followers)
    if (not is_empty_value(old_followers) and followers_ratio is not None
            and followers_ratio > 0.20
            and same_value('followers', old_followers, after.get('followers'))):
        return False, ('needs_manual_review：粉丝漂移超过±20%，旧值已保留；'
                       f'旧值={old_followers!r}，采集值={collected_followers!r}，'
                       f'漂移={followers_ratio:.1%}'), after, marks

    kind = target['contact_verdict']['gray_kind']
    required = {'only_category': ['category'], 'only_followers': ['followers'],
                'multiple': ['category', 'followers']}[kind]
    same_verified = []
    for field in required:
        new = after.get(field)
        if not verdict._present(new, field):
            return False, f'未采到有效{field}', after, marks
        mark = marks.get(field) or {}
        if mark.get('tier') == '实测' and int(mark.get('at') or 0) >= started_ms:
            continue
        old = before.get(field)
        # 非空旧值只有两种合法结果：同值核验，或 followers ±20% 内由服务端更新并留标。
        if not is_empty_value(old) and same_value(field, new, collected.get(field)):
            same_verified.append(field)
            continue
        return False, (f'{field} 未取得可落库的新实测值；旧值保留，采集值='
                       f'{collected.get(field)!r}，库值={new!r}'), after, marks

    if same_verified:
        conn = connect(readonly=False)
        try:
            field_marks.write_marks(conn, target['id'], same_verified,
                                    '实测', 'collect_verify_same')
            conn.commit()
        finally:
            conn.close()
        after, marks = snapshot(target['id'])
    notes = []
    if same_verified:
        notes.append('同值核验标记: ' + ','.join(same_verified))
    if drift_updated:
        notes.append('粉丝±20%内漂移更新并留历史')
    if not notes:
        notes.append('新值只补空入库')
    return True, '成功；' + '；'.join(notes), after, marks


def run_one(target):
    before, _ = snapshot(target['id'])
    started_ms = int(time.time() * 1000)
    res = http_json(WORKER + '/collect', {
        'name': target['name'], 'douyin_id': target.get('douyin_id') or '',
        'only_empty': True,
    })
    cid = res.get('collect_id')
    if not cid or res.get('only_empty') is not True:
        raise RuntimeError(f'worker 未确认只补空模式: {res}')
    print(f"SUBMIT {target['name']} @{target.get('douyin_id')} {cid}", flush=True)
    deadline = time.time() + 35 * 60
    seen = False
    while time.time() < deadline:
        time.sleep(5)
        try:
            job = http_json(f'{WORKER}/jobs/{cid}')
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f'POLL_RETRY {cid} {exc}', flush=True)
            continue
        if job.get('error') == 'not found' and not seen:
            continue
        seen = True
        status = job.get('status')
        if status == 'done':
            ok, note, after, marks = verify_result(target, before, started_ms, cid)
            return {'id': target['id'], 'name': target['name'],
                    'douyin_id': target.get('douyin_id'), 'collect_id': cid,
                    'ok': ok, 'reason': note, 'archive_only_empty': True,
                    'category': after.get('category'), 'followers': after.get('followers'),
                    'category_mark': marks.get('category'),
                    'followers_mark': marks.get('followers'),
                    'verdict_after': after.get('contact_verdict')}
        if status in ('failed', 'need_login'):
            err = job.get('error') or status
            return {'id': target['id'], 'name': target['name'],
                    'douyin_id': target.get('douyin_id'), 'collect_id': cid,
                    'ok': False, 'reason': err, 'need_login': status == 'need_login',
                    'risk': bool(RISK_RE.search(err))}
    return {'id': target['id'], 'name': target['name'],
            'douyin_id': target.get('douyin_id'), 'collect_id': cid,
            'ok': False, 'reason': '采集超时（35 分钟）', 'risk': False}


def save_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding='utf-8')


def cmd_plan(args):
    rows = load_rows()
    selected = targets(rows, args.phase)
    out = {'phase': args.phase, 'created_at': int(time.time() * 1000),
           'distribution': dist(rows), 'count': len(selected),
           'targets': [{'id': r['id'], 'name': r['name'], 'douyin_id': r.get('douyin_id'),
                        'gray_kind': r['contact_verdict']['gray_kind'],
                        'category': r.get('category'), 'followers': r.get('followers')}
                       for r in selected]}
    path = Path(args.output) if args.output else ROOT / 'data' / f'p0-2-{args.phase}-plan.json'
    save_report(path, out)
    print(json.dumps({'plan': str(path), 'count': len(selected),
                      'gray_kinds': dict(collections.Counter(
                          r['contact_verdict']['gray_kind'] for r in selected))},
                     ensure_ascii=False))
    for i, row in enumerate(selected, 1):
        print(f"{i:03d}\t{row['contact_verdict']['gray_kind']}\t{row['name']}\t{row.get('douyin_id')}")


def cmd_run(args):
    started = time.time()
    before_rows = load_rows()
    by_id = {r['id']: r for r in before_rows}
    plan_path = ROOT / 'data' / f'p0-2-{args.phase}-plan.json'
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    planned = plan['targets']
    original_total = len(planned)
    planned = planned[args.start:args.start + args.limit if args.limit else None]
    selected = []
    for entry in planned:
        target = by_id.get(entry['id'])
        if not target:
            selected.append(entry)
            continue
        # 使用固定计划里的 gray_kind；即使中途有人转绿，后续序号也不会漂移。
        target['contact_verdict'] = dict(target.get('contact_verdict') or {})
        target['contact_verdict']['gray_kind'] = entry['gray_kind']
        selected.append(target)
    path = Path(args.report) if args.report else ROOT / 'data' / (
        f'p0-2-{args.phase}-run-{time.strftime("%Y%m%d-%H%M%S")}.json')
    report = {'phase': args.phase, 'original_total': original_total,
              'start': args.start, 'limit': args.limit,
              'started_at': int(started * 1000), 'distribution_before': dist(before_rows),
              'results': [], 'stopped': False, 'stop_reason': ''}
    try:
        require_login()
    except Exception as exc:
        report.update(stopped=True, stop_reason=str(exc))
        save_report(path, report)
        print('需要登录' if '需要登录' in str(exc) else str(exc), flush=True)
        return 2
    for index, target in enumerate(selected, 1):
        if time.time() - started >= args.max_seconds:
            report.update(stopped=True, stop_reason=f'本块达到 {args.max_seconds} 秒时限，停止接收新任务')
            break
        try:
            require_login()
        except Exception as exc:
            report.update(stopped=True, stop_reason='需要登录' if '需要登录' in str(exc) else str(exc))
            break
        result = run_one(target)
        report['results'].append(result)
        report['success_count'] = sum(bool(r.get('ok')) for r in report['results'])
        report['failure_count'] = len(report['results']) - report['success_count']
        save_report(path, report)
        print(f"RESULT {index}/{len(selected)} {target['name']} "
              f"{'OK' if result.get('ok') else 'FAIL'} {result.get('reason')}", flush=True)
        if result.get('need_login'):
            report.update(stopped=True, stop_reason='需要登录')
            break
        if result.get('risk') or '发现旧值覆盖' in str(result.get('reason')):
            report.update(stopped=True, stop_reason=f"风控/异常/覆盖闸停止: {result.get('reason')}")
            break
        if index % 5 == 0 and index < len(selected):
            pause = random.randint(30, 60)
            print(f'PACE_SLEEP {pause}s after {index}', flush=True)
            time.sleep(pause)
    after_rows = load_rows()
    report['distribution_after'] = dist(after_rows)
    report['success_count'] = sum(bool(r.get('ok')) for r in report['results'])
    report['failure_count'] = len(report['results']) - report['success_count']
    report['success_rate'] = (report['success_count'] / len(report['results'])
                              if report['results'] else 0)
    report['finished_at'] = int(time.time() * 1000)
    save_report(path, report)
    print('SUMMARY ' + json.dumps({k: report[k] for k in (
        'original_total', 'success_count', 'failure_count', 'success_rate',
        'stopped', 'stop_reason', 'distribution_before', 'distribution_after')},
        ensure_ascii=False), flush=True)
    print('REPORT ' + str(path), flush=True)
    return 1 if report['stopped'] else 0


def cmd_summary(_args):
    print(json.dumps(dist(load_rows()), ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    plan = sub.add_parser('plan')
    plan.add_argument('--phase', choices=PHASES, required=True)
    plan.add_argument('--output')
    plan.set_defaults(func=cmd_plan)
    run = sub.add_parser('run')
    run.add_argument('--phase', choices=PHASES, required=True)
    run.add_argument('--start', type=int, default=0)
    run.add_argument('--limit', type=int, default=0)
    run.add_argument('--max-seconds', type=int, default=6900)
    run.add_argument('--report')
    run.set_defaults(func=cmd_run)
    summary = sub.add_parser('summary')
    summary.set_defaults(func=cmd_summary)
    args = parser.parse_args()
    raise SystemExit(args.func(args))


if __name__ == '__main__':
    main()
