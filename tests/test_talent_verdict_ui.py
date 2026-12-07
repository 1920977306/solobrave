# -*- coding: utf-8 -*-
"""P0-2 列表判断：Node 真执行四态 HTML，灰行必须可见缺什么和怎么补。"""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / 'js/inline-07.js').read_text(encoding='utf-8')
HTML = (ROOT / 'index.html').read_text(encoding='utf-8')


def test_verdict_renderer_real_node_behavior():
    start = JS.index('function sb2TalentsEsc')
    end = JS.index('/* ★ MVP1: 单行 HTML 渲染 */', start)
    helpers = JS[start:end]
    probe = r"""
const green = sb2TalentsVerdictHtml({key:'green',emoji:'🟢',label:'值得联系',summary:'实测类目匹配 · 粉丝 12.2 万 · 联系方式已核验',gaps:[],action:''});
if (!green.includes('v-green') || !green.includes('12.2 万')) throw new Error(green);
const gray = sb2TalentsVerdictHtml({key:'gray',emoji:'⚪',label:'信息不足',summary:'关键判断字段不足',gaps:[{field:'followers',label:'粉丝数',status:'待核',action:'重新采集主页粉丝数'},{field:'contact',label:'联系方式',status:'未采集',action:'查看主页或私信补录'}],action:'重新采集主页粉丝数；查看主页或私信补录'});
for (const text of ['v-gray','缺：粉丝数（待核）、联系方式（未采集）','补：重新采集主页粉丝数；查看主页或私信补录']) {
  if (!gray.includes(text)) throw new Error(gray);
}
const yellow = sb2TalentsVerdictHtml({key:'yellow',emoji:'🟡',label:'再看看',summary:'缺联系方式',gaps:[],action:''});
if (!yellow.includes('v-yellow')) throw new Error(yellow);
const red = sb2TalentsVerdictHtml({key:'red',emoji:'🔴',label:'别碰',summary:'类目不匹配',gaps:[],action:''});
if (!red.includes('v-red')) throw new Error(red);
const fallback = sb2TalentsVerdictHtml(null);
if (!fallback.includes('信息不足') || !fallback.includes('刷新列表重试')) throw new Error(fallback);
const hostile = sb2TalentsVerdictHtml({key:'gray',label:'<img src=x onerror=alert(1)>',summary:'<svg onload=alert(1)>',gaps:[],action:'\" onmouseover=alert(1)'});
if (hostile.includes('<img') || hostile.includes('<svg') || hostile.includes('\" onmouseover=alert')) throw new Error('未转义: '+hostile);
if (!hostile.includes('&lt;img') || !hostile.includes('&quot; onmouseover=alert')) throw new Error('转义结果缺失: '+hostile);
"""
    result = subprocess.run(['node', '-e', helpers + probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_verdict_column_css_colspan_and_cache_are_wired():
    assert '<th>判断</th>' in HTML
    assert 'colspan="13"' in HTML
    assert 'js/inline-07.js?v=talentverdict1a20261207' in HTML
    for cls in ('sb2-talents-verdict-cell', 'sb2-talents-verdict-gaps',
                'sb2-talents-verdict-action'):
        assert '.' + cls in HTML
    assert "sb2TalentsVerdictHtml(t.contact_verdict)" in JS
    assert 'colspan="12"' not in JS


def test_rule_engine_lives_in_server_not_browser():
    # 浏览器只渲染；阈值和结论由 talent_verdict.py 单点生成。
    assert 'function sb2TalentsVerdictHtml' in JS
    assert '10000 <=' not in JS
    assert '500000' not in JS
