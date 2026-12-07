# -*- coding: utf-8 -*-
"""P0-2 列表判断：Node 真执行四态 HTML、分数构成与灰层分档。"""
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
const fixtures = [
  {key:'green',emoji:'🟢',label:'值得联系',summary:'综合匹配度达到联系标准',score_text:'类目40+粉丝25+评分20+店铺15=100',cls:'v-green'},
  {key:'yellow',emoji:'🟡',label:'再看看',summary:'综合匹配度中等，需商务复核',score_text:'类目0+粉丝25+评分10+店铺15=50',cls:'v-yellow'},
  {key:'gray',emoji:'⚪',label:'只缺类目',summary:'类目待补，粉丝已达标',score_text:'类目0+粉丝25+评分0+店铺8=33',cls:'v-gray'},
  {key:'red',emoji:'🔴',label:'别碰',summary:'实测类目不匹配，且综合匹配度低于 25 分',score_text:'类目0+粉丝0+评分20+店铺0=20',cls:'v-red'}
];
for (const v of fixtures) {
  const html = sb2TalentsVerdictHtml(v);
  for (const text of [v.cls,v.label,v.summary,v.score_text,'sb2-talents-verdict-score']) {
    if (!html.includes(text)) throw new Error(html);
  }
}
const gray = sb2TalentsVerdictHtml({key:'gray',emoji:'⚪',label:'只缺粉丝',summary:'粉丝待补，类目已匹配',score_text:'类目40+粉丝0+评分0+店铺0=40',gaps:[{field:'followers',label:'粉丝数',status:'待核',action:'重新采集主页粉丝数'}],action:'重新采集主页粉丝数'});
for (const text of ['缺：粉丝数（待核）','补：重新采集主页粉丝数']) {
  if (!gray.includes(text)) throw new Error(gray);
}
if (gray.includes('联系方式')) throw new Error(gray);
const fallback = sb2TalentsVerdictHtml(null);
if (!fallback.includes('信息不足') || !fallback.includes('刷新列表重试')) throw new Error(fallback);
const hostile = sb2TalentsVerdictHtml({key:'gray',label:'<img src=x onerror=alert(1)>',summary:'<svg onload=alert(1)>',score_text:'<b>100</b>',gaps:[],action:'\" onmouseover=alert(1)'});
if (hostile.includes('<img') || hostile.includes('<svg') || hostile.includes('<b>') || hostile.includes('\" onmouseover=alert')) throw new Error('未转义: '+hostile);
if (!hostile.includes('&lt;img') || !hostile.includes('&lt;b&gt;') || !hostile.includes('&quot; onmouseover=alert')) throw new Error('转义结果缺失: '+hostile);
"""
    result = subprocess.run(['node', '-e', helpers + probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_verdict_column_css_colspan_and_cache_are_wired():
    assert '<th>判断</th>' in HTML
    assert 'colspan="13"' in HTML
    assert 'js/inline-07.js?v=talentverdict2a20261207' in HTML
    for cls in ('sb2-talents-verdict-cell', 'sb2-talents-verdict-gaps',
                'sb2-talents-verdict-action', 'sb2-talents-verdict-score'):
        assert '.' + cls in HTML
    assert "sb2TalentsVerdictHtml(t.contact_verdict)" in JS
    assert 'colspan="12"' not in JS


def test_rule_engine_lives_in_server_not_browser():
    # 浏览器只渲染；类目基准、权重和阈值由 talent_verdict.py 单点生成。
    assert 'function sb2TalentsVerdictHtml' in JS
    assert '10000 <=' not in JS
    assert '500000' not in JS
    assert 'score >= 70' not in JS
