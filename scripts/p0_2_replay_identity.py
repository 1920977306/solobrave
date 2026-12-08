#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线回放串号归档；只读文件，不启动浏览器、不发送采集任务。"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import buyin_worker as worker  # noqa: E402

SAMPLES = ('搭配师W', '嘉嘉嘉曼（生活版）', '海贸箱包有限公司', '明赫箱包7')


def replay_file(path):
    archive = json.loads(Path(path).read_text(encoding='utf-8'))
    fields = archive.get('fields') or {}
    target = archive.get('name') or ''
    actual = fields.get('name') or ''
    try:
        worker._assert_collect_identity(target, actual)
    except worker.CollectIdentityMismatch as exc:
        blocked, error = True, str(exc)
    else:
        blocked, error = False, '错误：最终身份闸放行了串号归档'
    evidence_keys = sorted(key for key in archive
                           if any(token in key.lower()
                                  for token in ('search', 'candidate', 'click', 'result')))
    return {
        'file': str(path), 'target_name': target,
        'requested_douyin_id': archive.get('douyin_id'),
        'actual_page_name': actual,
        'archive_fields_douyin_id_untrusted': fields.get('douyin_id'),
        'profile_identity_verified': False,
        'identity_evidence_gap': '归档 fields.douyin_id 可能由请求参数回填，不能证明主页抖音号；需主页平台 aweme_id 或可见主页抖音号。',
        'actual_page_followers': fields.get('followers'),
        'wrong_identity_blocked': blocked, 'gate_result': error,
        'pre_click_search_evidence': evidence_keys,
        'target_result_rank': None,
        'target_in_results': None,
        'list_fully_loaded_before_click': None,
        'evidence_limit': '归档只有最终详情页字段与截图，无点击前搜索列表/DOM，不能判定目标排位或当时列表加载状态。',
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--archive-dir', type=Path,
                        default=ROOT / 'data' / 'buyin_browser' / 'archives')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    rows = [replay_file(args.archive_dir / f'daren_{name}.json') for name in SAMPLES]
    report = {
        'mode': 'offline_archive_only', 'new_collect_jobs_sent': 0,
        'count': len(rows), 'all_wrong_identities_blocked': all(r['wrong_identity_blocked'] for r in rows),
        'samples': rows,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text + '\n', encoding='utf-8')
    print(text)
    return 0 if report['all_wrong_identities_blocked'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
