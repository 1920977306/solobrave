# -*- coding: utf-8 -*-
"""P0-1 四档角标：Node 真执行 JS helper，兼查接线与缓存版本。"""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "js/inline-07.js").read_text(encoding="utf-8")
HTML = (ROOT / "index.html").read_text(encoding="utf-8")


def test_credibility_helpers_real_node_behavior():
    start = JS.index("function sb2TlnEsc")
    end = JS.index("/* 打开 drawer", start)
    helpers = JS[start:end]
    probe = r"""
const cases = [
  [{field_marks:{followers:{tier:'实测',source:'collect_overwrite',at:1796625630864}}}, 'followers', 122000, 'sb2-tln-cred-real', '>实测</span>'],
  [{field_marks:{followers:{tier:'估算',source:'name_search'}}}, 'followers', 9000, 'sb2-tln-cred-estimated', '>推断</span>'],
  [{field_marks:{}}, 'followers', 9000, 'sb2-tln-cred-stale', '>待核</span>'],
  [{field_marks:{followers:{tier:'实测',source:'old'}}}, 'followers', 0, 'sb2-tln-cred-empty', '>未采集</span>'],
  [{field_marks:{followers:{tier:'过期',source:'baseline'}}}, 'followers', 9000, 'sb2-tln-cred-stale', '>待核</span>']
];
for (const [t, f, v, cls, label] of cases) {
  const html = sb2TlnCredMark(t, f, v);
  if (!html.includes(cls) || !html.includes(label)) throw new Error(html);
}
const hostile = sb2TlnCredMark({field_marks:{x:{tier:'实测',source:'\" onmouseover=alert(1)'}}}, 'x', 1);
if (!hostile.includes('&quot; onmouseover=alert') || hostile.includes('\" onmouseover=alert')) throw new Error('source 引号未转义');
"""
    result = subprocess.run(["node", "-e", helpers + probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_credibility_css_and_cache_bump():
    for cls in ("sb2-tln-cred-real", "sb2-tln-cred-estimated", "sb2-tln-cred-stale", "sb2-tln-cred-empty"):
        assert "." + cls in HTML
    assert 'js/inline-07.js?v=talentverdict2a20261207' in HTML


def test_detail_panels_actually_call_credibility_helper():
    # 身份 pills、概况 KPI 循环、带货卡/信息格、粉丝维度四处接线。
    assert "sb2TlnCredMark(t, 'douyin_id', t.douyin_id)" in JS
    assert "k.field, k.raw" in JS
    assert "sb2TlnCredMark(t, field, raw)" in JS
    assert "d.key, v" in JS
