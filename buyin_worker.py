#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
buyin_worker.py — 巨量百应自动采集 worker（系统 AI 的"手"）

解决：系统 AI 员工无法控制浏览器的问题。
架构：员工/客户只往 talent_collects 队列丢「达人名称 + 抖音号」，本 worker
轮询队列 → 驱动常驻 Playwright 浏览器（团长端 buyin.jinritemai.com，登录态
持久化在本机 user-data-dir）→ 像人一样搜索→点进主页→逐 tab 点击翻页 →
抓取 XHR JSON + DOM 快照 → GLM-4.7 结构化提取 → 写回达人库（走 solobrave
HTTP API，复用去重/归属逻辑）→ 回写队列 done/failed。

运行：/Users/qichen/Library/Application\ Support/kimi-desktop/daimon-share/daimon/runtime/python/bin/python3 buyin_worker.py
控制口：http://127.0.0.1:8095  (/health /open /collect /jobs/<id> /shots/ /square-scan /square-decide /square-report)

风控纪律（P2-⑦，2026-11-18 起入任务书，老大总授权）：
- 禁止页面外重放任何历史签名 URL（11-18 09:41 实案：模型重放 8 天前旧签名 URL
  触发风控码 10001010A）。
- 诊断/复盘只走当前页面内会话（scan 工具的正常翻页调用不受限）。

日报段标题规范（P1-⑨ 附项，2026-11-18）：
- 推荐名单段必须用 canonical 标题「每日推荐」——补扫/手工班与正班同一锚点，
  验收脚本 check_daily_recommendations.py 按此对拍（11-18 补扫班用「值得联系」
  段致检查1红灯、实质 2=2 的格式偏差实案）。
"""

import difflib
import json
import os
import random
import re
import secrets
import sqlite3
import subprocess
import threading
import concurrent.futures
import time
import traceback
import urllib.request
import urllib.error
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ★ 2026-10-22：LLM 文本清洗（剥推理块）的唯一实现在 daren_bot/llm_text.py。
#   本 worker 是独立脚本，但与 daren_bot 同仓 → 把仓库根加进 sys.path 直接引用，
#   避免「同一条逻辑三份拷贝、其中两份各带一个 bug」（2026-10-22 踩坑记录）。
#
# ★ 2026-10-22：LLM **降级环**的唯一事实来源在 daren_bot/llm_channels.py。
#   本 worker 原来自己维护一份环（第三份拷贝），只支持 OpenAI 协议 ⇒
#   装不下「贾维斯自己」（Code 订阅 Anthropic 环），
#   商品采集 / 报告摘要链只剩套餐 key 一个活环（老大：「kimi 没额度只能你来」）。
import sys as _sys
# 必须以当前文件所在仓库为根：隔离 worktree/clone 不能偷读 prod 的旧模块。
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import buyin_auth  # noqa: E402  ★ 登录态判定的**单一真源**（见 buyin_auth.py）
from daren_bot import llm_channels  # noqa: E402
from daren_bot import llm_text  # noqa: E402
from daren_bot import llm_usage  # noqa: E402
try:
    from tools import talent_merchant as _talent_merchant  # noqa: E402
    # ★ 商家号谓词单一真源（P2 隔离 2026-11-23）：形态学词表，decide 硬闸+入库打标
except Exception:                                               # pragma: no cover
    _talent_merchant = None

# ─────────────────────────────── 配置 ───────────────────────────────
PROD_DIR = Path('/Users/qichen/solobrave-prod')
DB_PATH = PROD_DIR / 'data' / 'solobrave.db'
SERVER_BASE = 'http://127.0.0.1:8080'          # solobrave 内部 HTTP API（8081 是 WS，别用）
WORKER_AGENT_ID = 'emp_1780199176680'          # Helen（商务），数据落她子库
BROWSER_DIR = PROD_DIR / 'data' / 'buyin_browser'
PROFILE_DIR = BROWSER_DIR / 'profile'          # 团长端登录态持久化目录
DAREN_PROFILE_DIR = BROWSER_DIR / 'profile_daren'  # 达人端独立 profile（同域不同身份，必须分开）
SHOTS_DIR = BROWSER_DIR / 'shots'
ARCHIVE_DIR = BROWSER_DIR / 'archives'
VIDEOS_DIR = BROWSER_DIR / 'videos'             # 拆解视频落地目录
LARK_CLI = '/opt/homebrew/bin/lark-cli'         # 妙记转写（launchd PATH 无 /opt/homebrew/bin，用绝对路径）
LOG_FILE = BROWSER_DIR / 'worker.log'
CONTROL_HOST, CONTROL_PORT = '127.0.0.1', 8095
BUYIN_SQUARE = 'https://buyin.jinritemai.com/dashboard/servicehall/daren-square'
BUYIN_HOME = 'https://buyin.jinritemai.com/'
# 达人端（商品库采集走这里：选品广场/商品详情在达人工作台）
# 老大实测：正确入口是抖音电商官网 www.douyinec.com → 右上角「登录」→ 达人工作台
DAREN_HOME = 'https://www.douyinec.com/'

# GLM-4.7（openai-completions 协议）— key 从 openclaw.json 读，不写死
OPENCLAW_CFG = Path.home() / '.openclaw' / 'openclaw.json'

TABS = ['概览', '直播详情', '视频详情', '粉丝分析', '带货分析', '历史带货评价']
JOB_TIMEOUT = 25 * 60           # 单任务硬超时（覆盖视觉 429 降级链耗时）
POLL_INTERVAL = 5               # 队列轮询秒数
XHR_MAX_PER_TAB = 60            # 每 tab 最多抓取的 XHR 数
DOM_SNAP_LIMIT = 9000           # 每 tab DOM 快照字数上限

for _d in (BROWSER_DIR, SHOTS_DIR, ARCHIVE_DIR, VIDEOS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

_log_lock = threading.Lock()


def log(msg):
    line = f'[{time.strftime("%m-%d %H:%M:%S")}] {msg}'
    with _log_lock:
        print(line, flush=True)
        try:
            with open(LOG_FILE, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except Exception:
            pass


# ─────────────────────────────── LLM (GLM-4.7) ───────────────────────────────
class LLMError(Exception):
    pass


def _zhipu_cfg():
    cfg = json.load(open(OPENCLAW_CFG, encoding='utf-8'))
    zp = cfg.get('models', {}).get('providers', {}).get('zhipu') or {}
    base = (zp.get('baseUrl') or 'https://open.bigmodel.cn/api/paas/v4/').rstrip('/')
    key = zp.get('apiKey') or ''
    if not key:
        raise LLMError('openclaw.json 缺少 zhipu apiKey')
    return base, key


def _strip_think(text: str) -> str:
    """剥掉 OpenAI 协议返回里混入的 <think>…</think> 推理块。

    ⚠️ 2026-10-22 实测：套餐环切到 MiniMax-M3（reasoning 模型）后，content 开头
    就是 '<think>We need answer…'，**直接写进 notes** → 画像摘要变成 1293 字的英文
    思维链，污染飞书 Base「报告摘要」+ H5 摘要 + 达人报告卡。
    唯一实现在 `daren_bot/llm_text.py`（executors.py 也用同一份，避免「同源同 bug」第三例）。
    """
    return llm_text.strip_think(text)


def _openai_chat(base, key, model, messages, max_tokens=8000, temperature=0.0,
                 timeout=180):
    """通用 OpenAI chat completions 调用（智谱/Kimi/MiniMax 同协议）。"""
    req = urllib.request.Request(
        base + '/chat/completions',
        data=json.dumps({
            'model': model,
            'messages': messages,
            'temperature': temperature,
            'max_tokens': max_tokens,
        }).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {key}'},
        method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raise LLMError(f'{model} http {e.code}: {e.read()[:300]}')
    except Exception as e:
        raise LLMError(f'{model} request failed: {e}')
    # ⚠️ 2026-10-21：同款「HTTP 200 ≠ 成功」—— MiniMax 会在 body 里塞
    #   base_resp.status_code（1008 insufficient balance 等），状态码仍是 200。
    #   只看 HTTP 码会把它当成功，然后拿到空 content → 报「empty content」，
    #   把余额问题伪装成模型问题，排查方向跑偏。
    bresp = data.get('base_resp') or {}
    if bresp.get('status_code'):
        raise LLMError(f'{model} {bresp.get("status_msg") or bresp.get("status_code")}')
    content = (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''
    content = _strip_think(content)
    if not content.strip():
        raise LLMError(f'{model} empty content')
    return content


def llm_chat(messages, max_tokens=8000, temperature=0.0, timeout=180, model='glm-4.7'):
    """调 GLM（OpenAI chat completions 协议），返回 content 字符串。"""
    base, key = _zhipu_cfg()
    return _openai_chat(base, key, model, messages, max_tokens=max_tokens,
                        temperature=temperature, timeout=timeout)


def llm_chat_fb(messages, max_tokens=8000, temperature=0.0, timeout=180,
                truncate_chars=None, site=llm_usage.SITE_WORKER):
    """跨厂家降级链（★ 2026-10-18 老大拍板: 智谱已去掉）。

    ★ 2026-10-22：**环与凭据全部来自 `daren_bot/llm_channels.py`（唯一事实来源）**，
    与问答链（`daren_bot/executors.py`）共用同一份降级环。

    为什么必须共用（这轮踩到的真问题）：
      老大说「kimi 现在没额度，只能你来」——「你」= Code 订阅 OAuth 环。
      但**这条环是 Anthropic 协议**（打 /messages），而本文件原来的环只会
      打 OpenAI 协议的 /chat/completions ⇒ 就算把 token 塞进来也调不通。
      结果：商品采集 / **报告摘要**链（`summarize_for_notes` → 本函数）
      只剩套餐 key 一个活环，套餐 key 一挂就全灭 ——
      而报告摘要正是老大要修的那一环。

    环序（LIFO，最稳的排最前）：套餐 API(Anthropic) → Code 订阅(Anthropic)
      → 套餐 API(OpenAI 冗余) → kimi(429) → 开放平台(402)。

    truncate_chars: 对 user 消息截断（32k 上下文也经不起 12 万字原材料）。
    """
    errs = []
    fb_messages = messages
    if truncate_chars:
        fb_messages = [dict(m, content=(m.get('content') or '')[:truncate_chars])
                       if m.get('role') == 'user' else m
                       for m in messages]
    with llm_usage.span(site):
        for ring in _text_fallback_cfgs():
            try:
                out = llm_channels.call_ring_messages(
                    ring, fb_messages, max_tokens=max_tokens,
                    temperature=temperature, timeout=timeout)
                if out and out.strip():
                    return out
                errs.append(f'{ring.get("model")} empty content')
            except Exception as e:
                errs.append(f'{ring.get("model")}: {str(e)[:120]}')
    raise LLMError('降级链全灭: ' + ' | '.join(errs))


def _openclaw_api_key(provider: str) -> str:
    """从 OpenClaw 拿 provider 的**真** API key。

    ⚠️ 2026-10-21 修复（本文件与 daren_bot/executors.py 同源同 bug）：
      openclaw.json 里 `models.providers.<name>.apiKey` 是**引用形式**
      `{'source': 'store', 'provider': 'default', 'id': 'MODEL_APIKEY_XXX'}`
      —— 不是密钥本身。真值在 `~/.openclaw/agents/<agent>/agent/models.json` 里。
      老代码直接把引用 dict 当 key 用（`if km.get('apiKey')` 对非空 dict 恒真），
      实际发出去的是 `Bearer {'source': 'store', ...}` → 必然 401。
      **症状**：降级链的 kimi / minimax 环从来没真正工作过，商品链接采集的
      「AI 提取商品字段」一步直接 401 失败 → 表现为「打开链接没有数据」。

    查找顺序：
      1. 各 agent 的 models.json（真 key 落盘处）—— 逐个 agent 找
      2. openclaw.json 里如果直接就是字符串（老版本/手工配置）也认
      3. 都是引用形式 → 返回空串（跳过该 provider），并记日志
    """
    home = Path.home() / '.openclaw'
    # openclaw.json 与 models.json 的 provider 命名不一致，需别名映射：
    #   openclaw.json: 'kimi'  → models.json: 'kimi-code'
    aliases = {'kimi': ('kimi', 'kimi-code')}
    names = aliases.get(provider, (provider,))
    # 1) models.json —— 真 key 在这
    for models_file in sorted(home.glob('agents/*/agent/models.json')):
        try:
            with open(models_file, encoding='utf-8') as f:
                mj = json.load(f)
        except Exception:
            continue
        mprovs = mj.get('providers') or {}
        for pname in names:
            pcfg = mprovs.get(pname)
            if not isinstance(pcfg, dict):
                continue
            key = pcfg.get('apiKey')
            if isinstance(key, str) and key and not key.startswith('{'):
                return key
    # 2) openclaw.json —— 可能是老版本的直接字符串
    try:
        with open(OPENCLAW_CFG, encoding='utf-8') as f:
            cfg = json.load(f)
        pcfg = (cfg.get('models', {}).get('providers', {}) or {}).get(provider) or {}
        key = pcfg.get('apiKey')
        if isinstance(key, str) and key and not key.startswith('{'):
            return key
    except Exception:
        pass
    return ''


def _env_api_key(name: str) -> str:
    """从项目根 .env 读 key（绝对路径，避开 CWD 依赖）。

    ★ 2026-10-22：实现搬到 `daren_bot/llm_channels.py`（唯一事实来源）。
    保留本函数名做薄壳。

    ⚠️ 2026-10-21 新增：MiniMax 套餐 key（sk-cp-…）是**唯一有额度的长期凭据**，
      必须排进降级环最前 —— 老的 kimi key 401 / 开放平台 402 会让整条链全灭。
      密钥只进 .env（AGENTS.md §7 规则 1），代码只读不算。
    """
    return llm_channels.env_api_key(name)

def _text_fallback_cfgs():
    """文字链路降级环 —— **唯一事实来源在 `daren_bot/llm_channels.py`**。

    ★ 2026-10-22 改：原来这里是**另一份独立拷贝**（同源同 bug 的第三例），
      只支持 OpenAI 协议 ⇒ 装不下「贾维斯自己」（Code 订阅 Anthropic 环），
      商品采集 / 报告摘要链因此只剩套餐 key 一个活环。
      现与问答链共用 `llm_channels.text_rings()`。

    返回：环 dict 列表（protocol/base/key/model/temp/auth/label/...）。
    """
    return llm_channels.text_rings()

def _balanced_json(text):
    """从文本中截取第一个 { 起到配平 } 的完整 JSON 段，忽略前后杂物。"""
    start = text.find('{')
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def extract_fields(collect_name, collect_douyin_id, tabs_dom, xhr_dump):
    """把原始采集材料交给 GLM-4.7 做结构化提取，返回 (fields_dict, usage_note)。"""
    material = {
        '目标达人名称': collect_name,
        '目标抖音号': collect_douyin_id or '（未提供，以名称匹配为准）',
        '各tab页面文本快照': tabs_dom,
        '抓取到的接口JSON（节选）': xhr_dump,
    }
    system = (
        '你是电商数据提取引擎。从巨量百应达人详情页采集材料中，提取指定达人的全部结构化字段。\n'
        '只输出一个 JSON 对象，不要输出任何其他文字、不要用 markdown 代码块。\n'
        '铁律：\n'
        '1. 只提取「目标达人」的数据，页面中出现的其他达人数据一律忽略\n'
        '2. 数值必须来自材料原文，严禁编造或估算；材料中没有的字段填 null，绝不猜测\n'
        '3. 金额区间（如 "¥100万-250万"）保留原文字符串，不要换算\n'
        '4. 百分比一律输出百分数数字（如 66 表示66%），严禁把图表计数当成百分比；'
        '括号里带%的才是百分比，纯数字是计数，不要混填\n'
        '5. 达人昵称/抖音号以页面顶部主页信息为准，原样照抄，不要增删字符\n'
        '输出字段（严格用这些 key）：\n'
        'name(昵称) douyin_id(抖音号,字符串) followers(粉丝数,整数) talent_type(达人类型) '
        'city(地区) level(等级) tags(平台标签,数组) fulfillment_score(履约分) rating_score(评价分) '
        'category(主推类目) content_style(内容标签) agency(所属机构) bio(简介) '
        'main_category(主推类目原文) data_period(统计周期) '
        'total_products(带货商品数,整数) total_history_days(历史带货天数) total_shops(合作店铺数) '
        'total_gmv_text(结算总额区间原文) live_ratio(直播销售占比数字) live_sessions(带货直播场次) '
        'live_views(直播观看人数,字符串) avg_live_gmv_text(场均结算额区间原文) live_gpm_text(直播GPM区间原文) '
        'video_ratio(视频销售占比数字) video_plays(视频播放量,字符串) single_video_settlement(单视频结算额区间原文) '
        'video_gpm_text(视频GPM区间原文) monthly_settlement(月结算额) '
        'price_distribution(价格带分布,对象) category_distribution(带货类目分布,对象) '
        'fan_gender(粉丝性别分布,对象) fan_age(粉丝年龄分布,对象) fan_region(粉丝地域分布,对象) '
        'fan_crowd(粉丝八大人群,对象) fan_price_range(粉丝价格偏好) '
        'video_completion_rate(视频完播率) video_interaction_rate(视频互动率) '
        'live_avg_watch(人均观看时长) live_peak_online(在线峰值) '
        'top_products(近期带货TOP商品,数组,每项含name/结算额区间/类目) '
        'recent_videos(近期带货视频,数组,每项含文案/发布时间/播放量/互动率/单视频结算额) '
        'cooperation_mode(合作模式) commission_note(佣金报价说明) rating_note(带货评价分说明)'
    )
    last_err = ''
    for attempt in (1, 2):
        try:
            content = llm_chat_fb([
                {'role': 'system', 'content': system},
                {'role': 'user', 'content': json.dumps(material, ensure_ascii=False)[:120000]},
            ], max_tokens=8000, truncate_chars=15000,
                site=llm_usage.SITE_WORKER_EXTRACT)
            candidate = _balanced_json(content)
            if candidate is None:
                raise LLMError(f'输出中找不到完整 JSON（第{attempt}次）: {content[:200]}')
            try:
                fields = json.loads(candidate)
            except Exception as e:
                raise LLMError(f'JSON 解析失败（第{attempt}次）: {e}; 末尾200字: ...{candidate[-200:]}')
            if not isinstance(fields, dict) or not fields.get('name'):
                raise LLMError(f'JSON 结构异常（第{attempt}次）: {str(fields)[:200]}')
            return fields
        except LLMError as e:
            last_err = str(e)
            log(f'  [LLM] 提取第{attempt}次失败: {last_err[:300]}')
    raise LLMError(last_err)


def _repair_json_text(s):
    """glm-4v 常把中文单位裸写进数字字段（"followers": 450万），补引号让它可解析。"""
    s = re.sub(r':\s*(-?[0-9][0-9.,]*[\u4e00-\u9fff%][^,\}\]]*)', r': "\1"', s)
    s = re.sub(r':\s*([\u4e00-\u9fff][^,\}\]"]*)', r': "\1"', s)
    return s


_VISION_NUMERIC_KEYS = {
    'followers', 'total_products', 'total_shops', 'average_price',
    'live_ratio', 'video_ratio', 'live_sessions', 'live_views',
    'video_completion_rate', 'video_interaction_rate', 'fan_growth',
    'fulfillment_score', 'rating_score',
}

# 区间类文本字段的常识校验：单视频结算额不可能到"万"级，模型把结算总额抄过来时能拦住
_VISION_TEXT_GUARDS = {
    'single_video_settlement': lambda s: '万' not in str(s) and '亿' not in str(s),
}


def _vision_text_ok(key, value) -> bool:
    guard = _VISION_TEXT_GUARDS.get(key)
    return guard(value) if guard else True


def _resolve_talent_name(fields_name, hint_name, profile_name):
    """档案名裁决：平台核验过的真名优先。

    三种必须用 profile_name 覆盖 fields_name 的情形：
      ① fields_name 为空；
      ② fields_name 是纯数字串（纯抖音号下单，名字就是号）；
      ③ fields_name 仍等于入参 hint_name —— 说明 extract_fields 没从 DOM 提出真名、
        兜底用了用户消息原样。生产实锤 2026-11-06：达人发
        「CO师傅分析一下这个账号呢 DJcoco888」⇒ 档案名变成整句请求话，
        报告标题跟着没法看（t_20359bf4/一百 同款污染）。
    DOM 提出过真名（≠入参、非纯数字）⇒ 尊重 DOM，不动。
    """
    if profile_name and (not fields_name or str(fields_name).isdigit()
                         or fields_name == hint_name):
        return profile_name
    return fields_name or hint_name or profile_name


def _vision_junk_value(v) -> bool:
    """视觉提取占位垃圾判定：None/空容器/纯零值。
    glm-4v 识别失败时常返回 {"男性": 0.0, "女性": 0.0}、0、'0.0'、'0%' 这类占位，
    绝不能写进 fields（会覆盖掉 DOM 提取的好数据）。"""
    if v is None or v == '' or v == [] or v == {}:
        return True
    if isinstance(v, (int, float)) and v == 0:
        return True
    if isinstance(v, str):
        s = v.strip().rstrip('%').strip()
        if s in ('0', '0.0', '0.00'):
            return True
    if isinstance(v, dict):
        nums = []
        for x in v.values():
            if isinstance(x, (int, float)):
                nums.append(float(x))
            elif isinstance(x, str):
                try:
                    nums.append(float(x.strip().rstrip('%')))
                except ValueError:
                    return False        # 有非数字值，当正常数据
        return bool(nums) and all(n == 0 for n in nums)
    if isinstance(v, list) and all(_vision_junk_value(x) for x in v):
        return True
    return False


# 视觉提取按 tab 聚焦的字段清单：一次索要 ~50 个字段会严重稀释读图精度，
# 每个 tab 用各自的字段清单单独读（实测覆盖率从 46 字段/多垃圾 → 52 字段/高可用）
_VISION_IRON = (
    '铁律：数值必须来自截图原文，严禁编造或估算；截图里确实没有的字段填 null。'
    '金额区间（如"¥250万-500万"）保留原文。百分数输出数字（54.74 表示54.74%）。'
    '只输出一个 JSON 对象，不要输出任何其他文字。'
)
_VISION_TAB_PROMPTS = {
    '概览': (
        '读巨量百应达人详情页【概览】tab截图。提取：'
        'content_total(发布内容总数,整数) watch_total(观看总次数,万字数字) '
        'live_count(直播场次) video_count_all(视频个数) tuwen_count(图文个数) '
        'history_videos(历史带货视频明细,数组,每项含title/publish_date/duration/views/likes/'
        'comments/settlement/到手价/原价,能读多少读多少) '
        'fan_gender/fan_age/fan_region/fan_crowd(粉丝画像分布,对象,百分比数字) '
        'fan_purchase_pref(粉丝购买偏好,如"服装22.68%") fan_consume_level(粉丝消费水平,对象) '
        'category_distribution(带货最多品类TOP5,对象,百分比数字) '
        'cooperating_brands_distribution(品牌集中度TOP5,对象,百分比数字) '
        'city(主页左侧达人地区,如"浙江·温州") level(主页达人等级,如"LV2") '
        'tags(主页标签pill数组,如["潜力合作","回复率高"]) '
        'bio(主页左侧达人简介全文) agency(主页左侧签约机构,显示"暂无"则null) '
        'related_company(主页左侧关联企业) '
        'fulfillment_score(履约分数字) rating_score(左侧带货评价总分数字) '
        'followers(主页左侧资料卡头部粉丝数,如"12.2万粉丝"务必换算成整数如122000) '
        'total_products(本tab带货数据卡的"带货商品总数"整数,以此为准勿取其他tab口径)。' + _VISION_IRON
    ),
    '带货分析': (
        '读巨量百应达人详情页【带货分析】tab截图。提取：'
        'total_gmv_text(结算总额) total_products(带货商品数) total_shops(合作店铺数) '
        'average_price(平均件单价) '
        'live_settlement_ratio/live_avg_gmv_text/live_gpm_text/live_product_count/'
        'live_shop_count/live_avg_price(直播带货数据块,无数据显示null) '
        'video_settlement_ratio/single_video_settlement/video_gpm_text/video_product_count/'
        'video_shop_count/video_avg_price(视频带货数据块)。' + _VISION_IRON
    ),
    '粉丝分析': (
        '读巨量百应达人详情页【粉丝分析】tab截图。提取：'
        'fan_gender/fan_age/fan_region/fan_crowd(分布对象,百分比数字。'
        '性别以页面文字摘要为准如"男性居多 54.74%"，不要凭饼图颜色猜) '
        'fan_feature_gender/fan_feature_age/fan_feature_region/fan_feature_crowd(粉丝特征pill,原样字符串) '
        'fan_price_range(消费偏好-客单价pill,原样照抄如"客单价100到200元(33%)") '
        'fan_category(消费偏好-偏好类目pill,原样照抄如"偏好服装(29%)") '
        'fan_city_tier(粉丝特征-城市线级pill,原样照抄如"三线城市(25%)") '
        'consume_pref_price/consume_pref_category(消费偏好pill,原样字符串) '
        'fan_growth(粉丝趋势-粉丝变化数,带符号整数,如122) fan_growth_rate(粉丝变化率,字符串,如"+2.38%") '
        'fan_consume_level(消费水平分布,对象)。'
        '若截图是"短视频观众"或"直播间观众"子tab：提取 video_audience_gender/video_audience_age/'
        'video_audience_crowd/video_audience_region(该场景观众画像分布,对象,百分比数字)。'
        + _VISION_IRON
    ),
    '评价详情': (
        '读巨量百应达人详情页【评价详情】tab截图。提取：'
        'review_count(全部) review_good(好评) review_mid(中评) review_bad(差评) '
        'rating_effect/rating_fulfill/rating_communication(三维分,无数据显示null) '
        'reviews(评价明细数组,每项: 商家名/星级/评价原文/联系电话/日期,联系电话原样照抄数字) '
        'review_contact(评价里出现的联系电话)。' + _VISION_IRON
    ),
    '场景分析': (
        '读巨量百应达人详情页【场景分析】tab截图。提取：'
        'video_scene_total(视频结算总额区间原文,如"100万-250万") '
        'video_scene_single(单视频结算额区间原文,如"2,500-5,000") '
        'video_scene_gpm(视频GPM区间原文,如"100-500") '
        'video_count_scene(视频数量,整数) video_plays_scene(播放量,整数) '
        'video_completion_rate_scene(完播率百分数) video_interaction_rate_scene(互动率百分数) '
        'video_likes_scene(点赞数) video_comments_scene(评论数) video_shares_scene(转发数) '
        'promotion_ratio(全域推广时段占比百分数,如98.41) '
        'live_scene/video_scene/tuwen_scene/chuchuang_scene(各场景数据对象,有则提取;'
        '页面显示"暂无数据"就填 null)。'
        '注意：该 tab 数据是"近30天只看带货视频"口径，与概览结算总额口径不同，原样照抄即可。'
        + _VISION_IRON
    ),
}
_VISION_TAB_KEYS = tuple(_VISION_TAB_PROMPTS.keys()) + ('视频详情', '直播详情')

# 各 tab 下需要点开才能看到的子 tab：默认子 tab 不代表全部，逐个点击补拍
_SUB_TABS = {
    '场景分析': ['视频', '图文', '橱窗'],          # 默认停"直播"
    '粉丝分析': ['粉丝团分析', '直播间观众', '短视频观众'],  # 默认停"粉丝分析"
}


def _fallback_cfgs():
    """视觉降级链 —— **唯一事实来源在 `daren_bot/llm_channels.py`**。

    ★ 2026-10-22 改：同 `_text_fallback_cfgs`，改为共用 `vision_rings()`。

    ★ 2026-12-06 更正：Code 订阅环**已加入**识图环（见 llm_channels.vision_rings
    环 0.5），Anthropic /messages + Bearer 实测读图正常（璐妈妈重放案：
    minimax 开放平台 402 欠费 + kimi 429 双灭时的唯一活环）。
    旧结论「529 不读图」（10-22）已失效——当时探针认证头用错（x-api-key，
    正解 Authorization: Bearer）。
    """
    return llm_channels.vision_rings()

def _vision_chat(base, key, model, prompt, content_parts, temperature=0.0,
                 timeout=300):
    """通用多模态 chat：content_parts 为 [{'type':'text'|'image_url'|'video_url',...}]。
    返回 content 字符串。"""
    req = urllib.request.Request(
        base + '/chat/completions',
        data=json.dumps({
            'model': model,
            'messages': [{'role': 'user', 'content':
                          [{'type': 'text', 'text': prompt}] + content_parts}],
            'temperature': temperature,
        }).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': f'Bearer {key}'},
        method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    return (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''


def _vision_extract_fields(shots):
    """glm-4v-plus 直接看 tab 截图做视觉提取，补齐 DOM 提取缺失/不准的字段。
    截图压缩后每 3 张一批（单次 6 张会 400），多批结果合并。
    返回 fields dict（key 与 extract_fields 对齐）；失败返回 {}（非致命）。"""
    import base64
    import io

    def _b64_img(path):
        from PIL import Image
        im = Image.open(path).convert('RGB')
        if im.width > 960:
            im = im.resize((960, int(im.height * 960 / im.width)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=82)
        return base64.b64encode(buf.getvalue()).decode()

    shots = [p for p in (shots or []) if not str(p).endswith('_profile.png')]
    if not shots:
        return {}
    prompt = (
        '你是电商数据提取引擎。给你某抖音达人在巨量百应详情页各 tab 的真实页面截图，'
        '逐张仔细读图，提取下列字段。只输出一个 JSON 对象，不要输出任何其他文字。\n'
        '铁律：\n'
        '1. 数值必须来自截图原文，严禁编造或估算；截图里确实没有的字段填 null\n'
        '2. 括号里带 % 的才是百分比，输出百分数数字（75 表示75%，0.6 表示0.6%）；纯数字是计数\n'
        '3. 金额区间（如 "¥250万-500万"）保留原文字符串，不要换算\n'
        '4. 五大标签（粉丝特征/消费偏好这类 pill 标签）原样照抄，包括百分比\n'
        '5. 评价明细里的商家名、评价内容、联系电话、日期都要；联系电话脱敏规则：'
        '原样照抄数字即可\n'
        '输出字段（严格用这些 key）：\n'
        'name(昵称) douyin_id(抖音号,字符串) followers(粉丝数,整数) talent_type(达人类型) '
        'city(地区) level(等级) tags(平台标签,数组) fulfillment_score(履约分) rating_score(评价总分) '
        'category(主推类目) content_style(内容标签) agency(所属机构) bio(简介) '
        'data_period(统计周期) '
        'total_products(带货商品数,整数) total_shops(合作店铺数) '
        'total_history_days(历史带货天数,整数) '
        'total_gmv_text(结算总额区间原文) '
        'live_ratio(直播销售占比数字) live_sessions(带货直播场次) '
        'avg_live_gmv_text(场均结算额区间原文) live_gpm_text(直播GPM区间原文) '
        'video_ratio(视频销售占比数字) video_count(带货视频数量,整数) '
        'video_plays(带货视频播放量,字符串) video_avg_plays(视频平均播放量,字符串) '
        'video_plays_range(近30天播放量区间,字符串,如"最低53,最高66.2万,均值2.78万") '
        'single_video_settlement(单视频结算额区间原文) video_gpm_text(视频GPM区间原文) '
        'monthly_settlement(月结算额) average_price(平均件单价) video_avg_price(视频平均件单价) '
        'video_completion_rate(视频完播率百分数) video_interaction_rate(视频互动率百分数) '
        'video_likes(点赞数) video_comments(评论数) video_shares(转发数) '
        'category_distribution(带货主推类目分布,对象,含全部类目) '
        'cooperating_brands(合作品牌分布,对象,含全部品牌) '
        'fan_gender(粉丝性别分布,对象) fan_age(粉丝年龄分布,对象) '
        'fan_region(粉丝地域分布,对象) fan_crowd(粉丝人群标签,对象) '
        'fan_price_range(粉丝价格偏好) content_preference(粉丝内容偏好,如"偏好服装37") '
        'fan_growth(粉丝变化数,带符号整数) fan_growth_rate(粉丝变化率,字符串) '
        'rating_effect(带货效果分) rating_fulfill(合作履约分) rating_communication(沟通态度分) '
        'review_count(评价总数) review_good(好评数) review_mid(中评数) review_bad(差评数) '
        'review_tags(评价标签及次数,对象) '
        'reviews(评价明细,数组,每项含商家/内容/电话/日期) '
        'review_contact(评价中出现的合作联系电话,字符串)'
    )
    # ★ 按 tab 分组聚焦提取：每 tab 用自己的字段清单，组内每 3 张一批；
    # 没匹配上已知 tab 的截图（旧版布局的视频详情/直播详情等）走全量通用清单
    groups: dict = {}
    for p in shots:
        base = Path(p).stem
        for kw in _VISION_TAB_KEYS:
            if kw in base:
                groups.setdefault(kw, []).append(p)
                break
        else:
            groups.setdefault('*', []).append(p)

    batches = []          # (prompt, [paths])
    for tab, paths in groups.items():
        tprompt = _VISION_TAB_PROMPTS.get(tab) or prompt
        for start in range(0, len(paths), 3):
            batches.append((tprompt, paths[start:start + 3]))

    merged = {}

    def _try_vision(base, key, model, prompt, batch, temperature=0.0,
                    protocol='openai', max_tokens=1500):
        """单次 vision 调用，返回通过校验的字段 dict；无 JSON/调用失败抛异常。
        ★ 2026-12-06 支持 anthropic 协议（code-sub OAuth 环：/messages + Bearer，
        OpenAI 协议在该通道 503 direct_route_not_configured，不可用）。"""
        if protocol == 'anthropic':
            blocks = [{'type': 'text', 'text': prompt}] + [
                {'type': 'image', 'source': {'type': 'base64',
                 'media_type': 'image/jpeg', 'data': _b64_img(p)}} for p in batch]
            req = urllib.request.Request(
                base + '/messages',
                data=json.dumps({
                    'model': model, 'max_tokens': max_tokens,
                    'messages': [{'role': 'user', 'content': blocks}],
                }).encode('utf-8'),
                headers={'Content-Type': 'application/json',
                         'Authorization': f'Bearer {key}',
                         'anthropic-version': '2023-06-01'},
                method='POST')
        else:
            imgs = []
            for p in batch:
                imgs.append({'type': 'image_url',
                             'image_url': {'url': f'data:image/jpeg;base64,{_b64_img(p)}'}})
            req = urllib.request.Request(
                base + '/chat/completions',
                data=json.dumps({
                    'model': model,
                    'messages': [{'role': 'user', 'content':
                                  [{'type': 'text', 'text': prompt}] + imgs}],
                    'temperature': temperature,
                }).encode('utf-8'),
                headers={'Content-Type': 'application/json',
                         'Authorization': f'Bearer {key}'},
                method='POST')
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = json.loads(resp.read().decode())
        if protocol == 'anthropic':
            content = ''.join(b.get('text', '') for b in (data.get('content') or []))
        else:
            content = (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''
        # ★ 2026-10-27: 先剥 think 块再提 JSON。实锤 M3 视觉输出常带 <think> 推理草稿
        #   → _balanced_json 找不到 JSON → 整批被判失败（昨晚三次采集批7/8 连续中招，
        #   kimi 环关闭后无活环兜底，直接「放弃」丢一个 tab 的字段）。
        content = _strip_think(content)
        candidate = _balanced_json(content)
        if not candidate:
            raise LLMError(f'视觉提取输出中无 JSON: {content[:200]}')
        try:
            vf = json.loads(candidate)
        except json.JSONDecodeError:
            vf = json.loads(_repair_json_text(candidate))
        if not isinstance(vf, dict):
            return None
        out = {}
        for k, v in vf.items():
            if k in ('name', 'douyin_id'):
                continue  # 身份字段以 DOM 提取+回填为准，视觉不覆盖
            if k in _VISION_NUMERIC_KEYS and not isinstance(v, (int, float)):
                continue  # 数字字段收到脏字符串直接丢弃，保留 DOM 值
            if k in ('total_products', 'total_shops', 'followers',
                     'average_price', 'total_history_days', 'video_count',
                     'rating_effect', 'rating_fulfill', 'rating_communication') and v == 0:
                continue  # 这些字段为 0 必是读图失败，不能覆盖 DOM 值
            if isinstance(v, dict) and any('全部' in str(kk) for kk in v):
                continue  # {"全部品牌":"全部品牌"} 这类占位垃圾
            if k == 'video_avg_price' and str(v) in ('¥0', '0', '0.0', ''):
                continue
            if k == 'video_plays_range' and ('最低0' in str(v) or '最高0' in str(v)):
                continue
            if k == 'fan_growth_rate' and str(v) in ('0%', '0.0%', ''):
                continue
            if not _vision_text_ok(k, v):
                continue  # 常识校验不过，保留 DOM 值
            if v not in (None, '', [], {}):
                out[k] = v
        return out

    # ★ 2026-10-27：串行批间 sleep(6) 限速 → 受控并发（≤3 批同时跑、启动错峰 1.5s）。
    #   每批的请求内容（提示词+截图+模型+重试降级）与串行版逐字一致，只是同时发；
    #   整体 20+min → ~5min，避免撞 JOB_TIMEOUT(25min) 硬超时导致尾批被放弃。
    _VISION_CONCURRENCY = 3

    def _run_batch(bidx, prompt, batch):
        # ★ 2026-10-18 老大拍板: 智谱已去掉, 视觉直接走 kimi → minimax
        # ★ 2026-10-22：环从 4 元组改为 dict（唯一事实来源，llm_channels.vision_rings()）
        for ring in _fallback_cfgs():
            fbase, fkey = ring['base'], ring['key']
            fmodel, ftemp = ring['model'], ring.get('temp', 1.0)
            fproto = ring.get('protocol', 'openai')
            fmax = ring.get('max_tokens', 1500)
            for attempt in (1, 2):
                try:
                    got = _try_vision(fbase, fkey, fmodel, prompt, batch, ftemp,
                                      protocol=fproto, max_tokens=fmax)
                    if got is not None:
                        if fmodel != 'moonshot-v1-8k-vision-preview':
                            log(f'  [LLM] 视觉提取批次{bidx}经 {fmodel} 完成')
                        return got
                except Exception as e:
                    log(f'  [LLM] 视觉提取批次{bidx}({fmodel})第{attempt}次失败: {str(e)[:120]}')
                    if ring.get('refresh') and '401' in str(e):
                        try:
                            import daren_bot.llm_channels as _lc
                            _t = _lc.code_sub_token()
                            if _t:
                                fkey = _t
                                log(f'  [LLM] 视觉提取批次{bidx} 401 → 已重读 code-sub 凭据重试')
                        except Exception:
                            pass
                    time.sleep(5)
        log(f'  [LLM] 视觉提取批次{bidx}放弃（非致命）')
        return {}

    results = {}
    with ThreadPoolExecutor(max_workers=_VISION_CONCURRENCY) as pool:
        futs = {}
        for bidx, (prompt, batch) in enumerate(batches, 1):
            futs[pool.submit(_run_batch, bidx, prompt, batch)] = bidx
            time.sleep(1.5)            # 错峰启动，避免突发并发触发 429
        for fut, bidx in futs.items():
            results[bidx] = fut.result()
    for bidx in sorted(results):       # 按批次序合并：与串行版「后批覆盖前批」语义一致
        merged.update(results[bidx])
    return merged


def analyze_talent(fields):
    """达人视角的账号深度诊断。报告读者是达人本人（客户），不是团长。
    返回 (verdict, analysis_text, reason)，失败返回 ('','','')。
    analysis_text 为分区文本：亮点/风险/建议/粉丝解读/选品方向/内容策略。"""
    # ★ fix/no-fabrication-guard (2026-10-18 实锤): 采集没抓到有效数据时绝不编造评估.
    #   小晴姑姑案例: 页面未加载成功, 字段只剩名字, 模型仍编出"粉丝量稳定增长、互动率较高".
    _ocr_len = len(str(fields.get('ocr_raw_fields') or ''))
    if (not fields.get('followers') and not fields.get('category')
            and not fields.get('total_products') and not fields.get('total_shops')
            and _ocr_len < 100):
        return ('数据不足',
                '【说明】这次采集没有获取到该账号的有效数据（主页数据为空或页面未正确加载），'
                '无法给出真实评估。重新采集后再看，以新报告为准。',
                'empty-collect')
    prompt = (
        '你是抖音电商达人的 AI 运营顾问。达人本人发来自己的账号数据，想知道自己账号做得怎么样、'
        '下一步该怎么提升带货。基于以下结构化数据产出深度账号诊断，用第二人称"你"对达人说话。\n'
        '只输出一个 JSON 对象：{"verdict":"潜力型|稳健型|待提升型",'
        '"highlights":["..."], "risks":["..."], "suggestions":["..."],'
        '"fan_insight":["..."], "product_directions":["..."], "content_strategy":["..."]}\n'
        '要求：每条 60 字以内，具体、有数据支撑、不喊空话；\n'
        'highlights 2-4 条（账号优势）；risks 1-3 条（不改进会影响带货的问题）；'
        'suggestions 2-4 条（达人自己的下一步动作：拍什么内容、要不要开播、选什么品、怎么涨粉）；\n'
        'fan_insight 2-3 条（解读粉丝画像对带货的含义：谁在看、买得起什么、爱买什么，'
        '结合性别/年龄/地域/消费水平/购买偏好给出判断）；\n'
        'product_directions 3-5 条（适合带的选品方向：类目、价格带、品牌/店铺类型，'
        '必须结合粉丝消费水平、已有类目分布、带货商品数等数据，给出"为什么是这类"的一句话理由）；\n'
        'content_strategy 2-4 条（内容策略：视频怎么拍、多久发一条、要不要开播、'
        '结合视频/直播占比和近期视频表现说）；\n'
        '所有数字必须来自输入数据，没有的维度不要硬编。'
        '输入里已有的带货数据（带过多少品、月结算多少）必须引用具体数字，'
        '禁止说"带货数据未体现"这类无视输入的话。\n'
        '【主营类目铁律】选品方向必须围绕输入里的主营类目（category/main_category/'
        'category_distribution 里的类目）展开，只能推荐主营类目内或强关联的类目；'
        '严禁给主营类目不相关的推荐（例如鞋靴箱包账号推荐美妆），违者该条作废。\n'
        '输入里没有合作品牌数据时，禁止编造具体品牌名（如"GelMirthmore"这类瞎编名字一律禁止），'
        '只能写"知名品牌""优质店铺"这类泛称。\n'
        '特别注意：average_price 是平均件单价（每单金额），不是月结算额；'
        'monthly_settlement 为空表示没有月结算数据，禁止拿件单价充当月结算，'
        '也不要编造"月结算仅X元"这类句子。'
    )
    safe = {k: v for k, v in fields.items() if not isinstance(v, (bytes, bytearray))}
    content = ''
    try:
        # 跨厂家降级: 智谱余额耗尽时走 kimi/moonshot → minimax, 评估不能空
        content = llm_chat_fb([
            {'role': 'user',
             'content': prompt + '\n【达人数据】' + json.dumps(safe, ensure_ascii=False)[:20000]},
        ], max_tokens=2200, temperature=0.0, truncate_chars=15000,
            site=llm_usage.SITE_WORKER_EVAL)
    except Exception as e:
        log(f'  [LLM] 达人评估降级链全灭（非致命）: {str(e)[:200]}')
        return '', '', ''
    try:
        candidate = _balanced_json(content)
        if not candidate:
            raise LLMError('评估输出无 JSON')
        obj = json.loads(candidate)
        verdict = str(obj.get('verdict') or '').strip()
        # 数据守卫：输入里没有月结算数据时，丢弃一切引用"月结算"的条目（弱模型爱拿件单价冒充）
        _no_ms = not fields.get('monthly_settlement')
        lines = []
        for title, key in (('亮点', 'highlights'), ('风险', 'risks'), ('建议', 'suggestions'),
                           ('粉丝解读', 'fan_insight'), ('选品方向', 'product_directions'),
                           ('内容策略', 'content_strategy')):
            items = obj.get(key) or []
            if _no_ms:
                items = [x for x in items if '月结算' not in str(x)]
            if items:
                lines.append(f'【{title}】')
                lines.extend(f'· {x}' for x in items[:6])
        return verdict, '\n'.join(lines), ''
    except Exception as e:
        log(f'  [LLM] 达人评估输出解析失败（非致命）: {e}')
        return '', '', ''


def summarize_for_notes(fields):
    """把提取结果压成 notes 摘要（达人档案速览）。跨厂家降级，智谱断供也能跑。"""
    try:
        content = llm_chat_fb([
            {'role': 'system', 'content':
             '把达人结构化数据写成 200 字以内的中文档案速览，纯文本无 markdown，'
             '格式：昵称/粉丝/地区/主营类目 | 核心数据（累计GMV、直播视频占比）| 粉丝画像要点 | 合作要点。'
             '所有数字必须来自输入，没有的写"未提供"。'
             '⚠️ 粉丝数和GMV一律用输入给的「万」单位写法（如 1.3万 / 25万-50万），**不要自己换算成原始数字**；'
             '不要输出「Draft:」这类草稿标签，也不要输出思考过程。'},
            {'role': 'user', 'content': json.dumps(fields, ensure_ascii=False)[:20000]},
        ], max_tokens=600, temperature=0.0, truncate_chars=15000,
            site=llm_usage.SITE_WORKER_NOTES)
        return content.strip()
    except Exception as e:
        log(f'  [LLM] notes 摘要失败（不影响主流程）: {e}')
        return ''


# ─────────────────────────────── 浏览器 ───────────────────────────────
class NeedLogin(Exception):
    pass


class ProductNotFound(Exception):
    """平台确实没有这个商品的数据（已下架 / 不在当前推广池）。

    ★ 单独一类：这不是技术故障 —— 重试、换链路（页面正文/截图）都没用，
      调用方应据此直接给用户指路（「发个商品截图我照样能看」）。
    """


def _browser_proc_alive(profile_dir) -> bool:
    """chromium 进程存在性检查（user-data-dir 精确匹配本 profile）。

    返回 False 的三种情况：进程真灭 / pgrep 不可用 / 探测超时 ——
    全部按「不可信即 False」处理，杜绝报喜不报忧。"""
    try:
        r = subprocess.run(
            ['pgrep', '-f', f'user-data-dir={profile_dir}'],
            capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


class Browser:
    """常驻 Playwright 浏览器（有头模式，登录态持久化）。"""

    def __init__(self, profile_dir=PROFILE_DIR, label='团长端'):
        self.profile_dir = Path(profile_dir)
        self.label = label
        self._pw = None
        self.ctx = None
        self.page = None
        self.lock = threading.Lock()
        # 常驻流量监听：人工在浏览器里手动操作也能抓到接口
        # （探针是「跑一次就退」，抓不到手动操作产生的请求）
        self.net_log = []
        self.net_enabled = True
        self.net_max = 800
        # 「带货内容」全量响应捕获（2026-11-07）：pack_detail dynamic 的
        # content_list 只在此接口给出，且**页面自己发的 XHR 必带平台签名、
        # 外部 fetch 重放经常被风控返回空 200**（19:43-19:55 实测三连空）。
        # 所以采集口 = 页面驱动（导航决策页 + 点带货内容 tab），在这里截全量
        # 响应。键 = promotion_id 与 product_id 都存，消费端按任一键取。
        self.kol_capture = {}

    def up(self):
        """双条件判定（P1 状态位脱钩修复 2026-12-09，嘉鹅案 dc_a8b9c6340509）：
          ① 进程存在性：user-data-dir 匹配的 chromium 进程在
          ② 通道 round-trip：ctx.cookies() 真走一次 CDP 往返（进程半死也判 False）
        任一不满足 ⇒ False。

        旧实现只查 ctx 引用非 None —— playwright 对象在浏览器进程全灭后
        引用照样存在，/health 恒报 browser_up=True（2026-12-09 18:5x 实测
        chromium 全灭、状态位仍 True，监控失明，看门狗价值打折）。"""
        if self.ctx is None:
            return False
        if not _browser_proc_alive(self.profile_dir):
            return False
        try:
            self.ctx.cookies()
            return True
        except Exception:
            return False

    def _attach_net(self):
        """在 context 级挂常驻 XHR/fetch 监听。

        ★ 为什么挂 context 而不是 page：人工可能在浏览器里新开 tab，
          context 级监听覆盖所有 page（含新 tab），漏不掉。
        ★ 为什么记 body：光有 URL 不知道返回结构，记 body 前 1200 字符
          才能判断「这个接口是不是商品列表」。
        """
        def _on_resp(resp):
            try:
                if resp.request.resource_type not in ('xhr', 'fetch'):
                    return
                u = resp.url
                bare = u.split('?', 1)[0]
                if bare.endswith(('.js', '.css', '.png', '.jpg', '.jpeg', '.webp',
                                  '.svg', '.gif', '.woff', '.woff2', '.ttf', '.mp4')):
                    return
                rec = {'t': time.strftime('%H:%M:%S'), 'm': resp.request.method,
                       's': resp.status, 'u': u[:400]}
                try:
                    pd = resp.request.post_data
                    if pd:
                        rec['pd'] = (pd if isinstance(pd, str)
                                     else pd.decode('utf-8', 'replace'))[:600]
                except Exception:
                    pass
                if self.net_enabled:
                    try:
                        ct = (resp.headers.get('content-type') or '')
                        # ⚠️ 只读 json 的 body：text/event-stream / chunked 长连接
                        #   在 sync API 回调里读 body 会**阻塞事件分发**，
                        #   把整个浏览器线程卡死（事件回调是同步执行的）。
                        #   大响应也跳过，避免一次性灌进内存。
                        cl = resp.headers.get('content-length')
                        big = cl.isdigit() and int(cl) > 2_000_000 if cl else False
                        if 'json' in ct and not big:
                            # 4000 字符：够装下 summary_promotions[0] 的商品主体
                            rec['b'] = resp.text()[:4000]
                            # ★ 带货内容全量捕获：net_log 只留 4000 字，这里
                            #   把完整 content_list 响应另存（resp.text 有缓存，
                            #   重复读不花钱）。只存有真实列表的响应。
                            if bare.endswith('/pc/selection/decision/pack_detail'):
                                try:
                                    j = json.loads(resp.text())
                                    d = (j or {}).get('data') or {}
                                    scd = ((d.get('model') or {}).get(
                                        'sale_content_data') or {})
                                    if isinstance(scd.get('content_list'), list) \
                                            and scd['content_list']:
                                        ent = {'at': time.time(),
                                               'promotion_id': str(d.get('promotion_id') or ''),
                                               'product_id': str(d.get('product_id') or ''),
                                               'text': json.dumps(j, ensure_ascii=False)}
                                        with _job_lock:
                                            for k in (ent['promotion_id'],
                                                      ent['product_id']):
                                                if k:
                                                    self.kol_capture[k] = ent
                                except Exception:
                                    pass
                    except Exception:
                        pass
                with _job_lock:
                    self.net_log.append(rec)
                    if len(self.net_log) > self.net_max:
                        del self.net_log[:len(self.net_log) - self.net_max]
            except Exception:
                return

        try:
            self.ctx.on('response', _on_resp)
        except Exception as e:
            log(f'[Browser:{self.label}] 网络监听挂载失败: {e}')

    def ensure(self):
        """确保浏览器已启动；返回主 page。"""
        if self.ctx is not None:
            try:
                if self.page and not self.page.is_closed():
                    return self.page
            except Exception:
                pass
        from playwright.sync_api import sync_playwright
        log(f'[Browser:{self.label}] 启动（有头模式，持久化目录 {self.profile_dir.name}）…')
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._pw = sync_playwright().start()
            self.ctx = self._pw.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=False,
                locale='zh-CN',
                timezone_id='Asia/Shanghai',
                viewport={'width': 1440, 'height': 900},
                args=['--disable-blink-features=AutomationControlled',
                      '--start-maximized'],
            )
        except Exception as e:
            # ⚠️ 2026-10-21 修：Playwright **sync API 一个线程只能有一个实例**。
            #   团长端浏览器已开着时再开达人端，会在这里抛
            #   「It looks like you are using Playwright Sync API inside the asyncio loop」。
            #   老代码只在 sync_playwright().start() 处识别 'asyncio loop'，
            #   异常实际抛在 launch_persistent_context → 走成了普通 Exception →
            #   **自愈机制（BrowserLoopPoisoned → 换线程）根本不触发**，
            #   结果是达人端永远起不来。
            #   现在整个启动段都识别，命中就抛 BrowserLoopPoisoned 交给自愈。
            msg = str(e)
            if ('asyncio loop' in msg or 'Sync API inside' in msg
                    or 'greenlet' in msg or 'event loop' in msg):
                self.ctx = None
                self.page = None
                self._pw = None
                raise BrowserLoopPoisoned(msg)
            raise
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self._attach_net()
        log(f'[Browser:{self.label}] 已启动')
        return self.page

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self.ctx = None
        self.page = None
        self._pw = None

    def health(self):
        """返回 (browser_up, logged_in)。

        ★★ 2026-10-25 修正：判定口径收拢到 `buyin_auth.judge_login_state()`（单一真源）。
          原来的写法是「URL 里含 login/passport ⇒ **直接**判未登录」，**排在 cookie 之前**
          ⇒ 实测假阴性：老大的登录态一直有效（cookie 有效期到 10-28 / 12-24），
            但页面刚打开时 URL 还停在带 login/passport 的地址
            ⇒ `/health` 报 `logged_in=false` ⇒ **老大白扫一次码**。
          ⇒ 现在健康检查**以 cookie 为准**（cookie 在就是登录态在）。
          ⚠️ 注意与采集前的 `_check_login_state()` **不是分叉，是分层**：
            健康检查只回答「登录态还在不在」（要宽松，别误报）；
            采集前只回答「这次访问通不通」（要严格，页面在登录页就得拦）。
          ★ 2026-11-23：登录态之外另有**身份态**（`identity()`）——
            登录≠身份正确，两者分开报，ready = up ∧ logged ∧ captain。
        """
        if not self.up():
            return False, False
        try:
            cookies = self.ctx.cookies()
            names = {c.get("name") for c in cookies}
            logged, _reason = buyin_auth.judge_login_state(
                self.page.url, names, self.label, prefer_page=False)
            return True, logged
        except Exception:
            # P1 修复 2026-12-09：通道 round-trip 抛错 = 浏览器不可信，
            # 不得再报 True（旧写法 return True, False 是状态位脱钩的第二病灶）
            return False, False

    def identity(self):
        """身份探测（仅团长端语义；dq_bbcb24792baa）→ 'captain'|'daren'|'unknown'。
        漂成达人版时 cookie 仍在（logged_in 假就绪），本探针读页面真值补位。
        页面不可读/异常 → 'unknown'，不猜。"""
        if not self.up():
            return 'unknown'
        try:
            body = self.page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 3000) : ''")
            return buyin_auth.classify_identity(self.page.url, body or '')
        except Exception:
            return 'unknown'


BROWSER = Browser(PROFILE_DIR, '团长端')
DAREN_BROWSER = Browser(DAREN_PROFILE_DIR, '达人端')
DAREN_LOGIN_MARK = buyin_auth.DAREN_COOKIE   # 达人端登录态核心 cookie（SSO daren 域）
# ★ 登录 cookie 名 / URL 判据已收拢到 buyin_auth.py（单一真源）——
#   2026-10-25 实测：两处口径不一致（一个要两个 cookie、一个要任一；一个 URL 优先、一个 cookie 优先）
#   ⇒ 出现过假阴性「登录态明明有效却报掉登录」，害老大白扫一次码。


# ─────────────────────────────── 采集管线 ───────────────────────────────
def _human_sleep(a=1.0, b=2.2):
    time.sleep(random.uniform(a, b))


def _robust_click(locator, tag=''):
    """常规点击 → force → JS dispatch 三级降级，应对拦截层。"""
    try:
        locator.click(timeout=8000)
        return True
    except Exception as e:
        log(f'  [Collect] 常规点击失败({tag})，降级 force: {type(e).__name__}')
    try:
        locator.click(timeout=5000, force=True)
        return True
    except Exception:
        pass
    try:
        locator.evaluate("el => el.click()")
        return True
    except Exception as e2:
        log(f'  [Collect] {tag} 点击彻底失败: {e2}')
        return False


def _attach_sniffer(page, bucket):
    """挂在 page 上，把所有 XHR/fetch 的 JSON 响应收进 bucket（list）。"""

    def _on_response(resp):
        try:
            if resp.request.resource_type not in ('xhr', 'fetch'):
                return
            ct = (resp.headers.get('content-type') or '')
            if 'json' not in ct:
                return
            body = resp.json()
            bucket.append({'url': resp.url[:300], 'body': body})
        except Exception:
            return

    page.on('response', _on_response)


def _check_login_state(page):
    """采集前的登录态闸门 —— **页面为准**（`prefer_page=True`）。

    ★ 与 `Browser.health()` 不是分叉，是**分层**：
      这里只回答「这次访问通不通」⇒ 页面真的停在登录页（服务端会话已死）
      必须拦住，否则会把登录页正文当数据抽走。
      判定口径统一在 `buyin_auth.judge_login_state()`（单一真源）。

    ★ 以登录 cookie 为准（ecom_us_lt_buyin 等），不做 QR 元素猜测——
      页面里的客服/联系二维码会造成误报。
    ★ 查全部域：cookie 按域存放，只查单个域可能漏掉（达人端 SSO 就在兄弟域上）
    """
    try:
        cookies = page.context.cookies()
        names = {c.get("name") for c in cookies}
    except Exception:
        names = set()
    logged, reason = buyin_auth.judge_login_state(
        page.url, names, "团长端", prefer_page=True)
    if not logged:
        raise NeedLogin(reason)


def _dump_page(page, tag, cid):
    """失败现场留存：截图 + HTML，便于离线分析 DOM。"""
    try:
        safe_tag = re.sub(r'[^\w]+', '_', tag)[:40]
        page.screenshot(path=str(SHOTS_DIR / f'dbg_{cid}_{safe_tag}.png'))
        html = page.content()
        (SHOTS_DIR / f'dbg_{cid}_{safe_tag}.html').write_text(html, encoding='utf-8')
        log(f'  [Debug] 现场已留存: dbg_{cid}_{safe_tag}.png/.html (url={page.url})')
    except Exception as e:
        log(f'  [Debug] 现场留存失败: {e}')


class SearchNoMatch(RuntimeError):
    """搜索无结果或没有精确匹配行：直接失败，绝不盲点或重试。"""


class ProfileIdentityMismatch(RuntimeError):
    """点击后的主页身份与目标不一致：只允许这一类失败重试，最多两次。"""


def _search_and_open(page, name, douyin_id, cid):
    """定位目标达人；无匹配不重试，点击后身份不一致最多再试 2 次。"""
    for attempt in range(3):
        try:
            return _search_and_open_once(page, name, douyin_id, cid)
        except ProfileIdentityMismatch as exc:
            log(f'  [Collect] 主页身份不一致（第 {attempt + 1}/3 次）: {exc}')
            if attempt == 2:
                raise
            _human_sleep(1.0, 2.0)
    raise AssertionError('unreachable')


def _search_and_open_once(page, name, douyin_id, cid):
    """返回 (profile_page, picked_name, identity)；搜索响应仅选行，主页响应才核验。"""
    id_driven = bool(douyin_id)
    search_term = douyin_id if id_driven else name
    search_xhr = []
    _attach_sniffer(page, search_xhr)
    page.goto(BUYIN_SQUARE, timeout=60000)
    page.wait_for_load_state('domcontentloaded')
    _human_sleep(2.5, 4)
    _check_login_state(page)
    _assert_collect_page_safe(page)
    log(f'  [Collect] 广场页已打开 url={page.url} 搜索词={"抖音号" if id_driven else "昵称"}:{search_term}')

    # 找搜索框（多候选）
    box = None
    used_sel = ''
    for sel in [
        'input[placeholder*="搜索"]',
        'input[placeholder*="达人"]',
        'div[class*="search"] input:visible',
        'input:visible >> nth=0',
    ]:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                box = loc.first
                used_sel = sel
                break
        except Exception:
            continue
    if box is None:
        _dump_page(page, 'no_search_box', cid)
        raise RuntimeError('找不到达人搜索框')
    log(f'  [Collect] 搜索框命中: {used_sel}')

    try:
        box.click(timeout=6000)
    except Exception:
        try:
            box.evaluate("el => el.focus()")
        except Exception:
            pass
    _human_sleep(0.3, 0.7)
    try:
        box.fill('')
        box.press_sequentially(search_term, delay=random.randint(60, 140))
    except Exception:
        box.fill(search_term)
    _human_sleep(0.8, 1.5)
    try:
        page.keyboard.press('Enter')
        box.press('Enter')
    except Exception:
        pass
    _human_sleep(2.5, 4)
    _assert_collect_page_safe(page)
    # 不能再以固定 sleep 冒充“列表已加载”：等到结果卡片或明确空态出现才选行。
    try:
        page.wait_for_function(
            """() => {
                const cards = document.querySelectorAll(
                    '[class*="list-table-info-right-name"],' +
                    '[class*="info-card-title-content"] > span,' +
                    'span[class^="index-module__title"]');
                if (Array.from(cards).some(el => (el.innerText || '').trim())) return true;
                return (document.body.innerText || '').split('\\n').some(line =>
                    /^(暂无相关达人|没有找到相关达人|搜索结果为空)$/.test(line.trim()));
            }""", timeout=15000)
    except Exception as exc:
        _dump_page(page, 'search_list_not_ready', cid)
        raise SearchNoMatch(
            f'搜索列表未加载完成或没有结果，昵称可能有误或号已注销: {name}') from exc

    picked, picked_name = _pick_result_row(
        page, name, douyin_id, cid, id_driven=id_driven, search_xhr=search_xhr)

    # 点击前先记录已打开页面，用于识别新开的 profile 标签页
    with page.context.expect_page(timeout=15000) as pop:
        clicked = _robust_click(picked, '达人搜索结果')
    if not clicked:
        _dump_page(page, 'result_click_failed', cid)
        raise RuntimeError('点击达人搜索结果失败')
    # 情况一：新开标签页打开主页
    try:
        profile = pop.value
        profile.wait_for_load_state('domcontentloaded')
        _human_sleep(2, 3)
        if 'daren-profile' in profile.url:
            identity = _verify_opened_profile(profile, name, picked_name, douyin_id, cid)
            return profile, picked_name, identity
    except RuntimeError:
        raise
    except Exception:
        pass
    # 情况二：当前页直接跳转
    _human_sleep(2, 3)
    if 'daren-profile' in page.url:
        identity = _verify_opened_profile(page, name, picked_name, douyin_id, cid)
        return page, picked_name, identity
    # 兜底：从现有页面里找 daren-profile
    for p in page.context.pages:
        if 'daren-profile' in p.url:
            identity = _verify_opened_profile(p, name, picked_name, douyin_id, cid)
            return p, picked_name, identity
    raise RuntimeError('点击后未进入达人主页')


def _name_close(nick, name):
    """昵称与目标名是否「同一人级别」的近似：
    前两字相同且长度差≤2（梦慈麻麻≈梦慈妈妈）。
    注意「璐妈妈」这类只共享后两字的不算。"""
    if nick == name:
        return True
    if len(name) < 2 or len(nick) < 2:
        return False
    return nick[:2] == name[:2] and abs(len(nick) - len(name)) <= 2


def _parse_fans(text):
    """从行文本里解析粉丝数（8.95万 / 203 / 1,718）。"""
    m = re.search(r'([\d.]+)\s*万', text)
    if m:
        try:
            return int(float(m.group(1)) * 10000)
        except ValueError:
            return 0
    m = re.search(r'粉丝[^\d]{0,6}([\d,]+)', text)
    if m:
        try:
            return int(m.group(1).replace(',', ''))
        except ValueError:
            return 0
    return 0


def _normalize_result_name(value):
    import unicodedata
    return ''.join(unicodedata.normalize('NFKC', str(value or '')).split()).casefold()


def _row_has_douyin_id(row_text, douyin_id):
    """抖音号必须是行内完整 token，避免短号被别的账号长号包含。"""
    if not douyin_id:
        return False
    return re.search(r'(?<![A-Za-z0-9_])' + re.escape(str(douyin_id)) +
                     r'(?![A-Za-z0-9_])', str(row_text or '')) is not None


def _select_result_row(rows, name, douyin_id, search_xhr=None):
    """选行可用平台搜索响应定位改名账号，但它永远不能替代主页身份核验。"""
    expected = _normalize_result_name(name)
    expected_id = _normalize_result_name(douyin_id)
    if douyin_id:
        for index, row in enumerate(rows):
            if _row_has_douyin_id(row.get('row_text'), douyin_id):
                return index, row, '抖音号精确匹配'
        platform_matches = [item for item in _profile_xhr_identities(search_xhr)
                            if _normalize_result_name(item['actual_douyin_id']) == expected_id]
        for index, row in enumerate(rows):
            nick = _normalize_result_name(row.get('nick'))
            if nick and any(_normalize_result_name(item['actual_name']) == nick
                            for item in platform_matches):
                return index, row, '平台搜索响应 aweme_id 精确匹配（仅供选行）'
    for index, row in enumerate(rows):
        if expected and _normalize_result_name(row.get('nick')) == expected:
            return index, row, '昵称精确匹配'
    raise SearchNoMatch(
        f'搜索结果无精确匹配，昵称可能有误或号已注销: {name}'
        + (f'（抖音号 {douyin_id}）' if douyin_id else ''))


def _pick_result_row(page, name, douyin_id, cid, id_driven=False, search_xhr=None):
    """枚举并记录 DOM 顺序，再按精确身份选行；id_driven 不再拥有首行特权。"""
    # 平台 2026-10 改版：list-table-info-right-name 下线，
    # 新 DOM 为 auxo-dorami-info-card-title-content > span.index-module__title___<hash>。
    nick_sels = ['[class*="list-table-info-right-name"]',
                 '[class*="info-card-title-content"] > span',
                 'span[class^="index-module__title"]']
    rows = []
    for nick_sel in nick_sels:
        try:
            nicks = page.locator(nick_sel)
            for i in range(min(nicks.count(), 30)):
                try:
                    nick = nicks.nth(i)
                    txt = (nick.inner_text() or '').strip()
                    if not txt:
                        continue
                    # 一直向上找含粉丝数据的整卡，避免把昵称块误当结果行。
                    row, row_text = None, ''
                    for level in range(1, 7):
                        cand = nick.locator(
                            'xpath=ancestor::*[contains(@class,"list-table") '
                            'or contains(@class,"info-card")][' + str(level) + ']')
                        if cand.count() == 0:
                            break
                        text = (cand.inner_text() or '')
                        if '粉丝' in text and len(text) < 2000:
                            row, row_text = cand, text
                            break
                    if row is None:
                        row = nick.locator('xpath=ancestor::*[self::div or self::a or self::li][position()<=4][1]')
                        row_text = (row.inner_text() if row.count() else '') or ''
                    rows.append({'row': row if row.count() else nick,
                                 'nick': txt, 'row_text': row_text,
                                 'fans': _parse_fans(row_text), 'dom_index': len(rows)})
                except Exception:
                    continue
            if rows:
                break
        except Exception:
            continue

    if not rows:
        # 老版 text= 兜底同样只负责枚举，不代表可以模糊选中。
        cands = page.locator(f'text={name}')
        for i in range(min(cands.count(), 30)):
            try:
                el = cands.nth(i)
                if not el.is_visible():
                    continue
                row = el.locator('xpath=ancestor::*[self::div or self::a or self::li][position()<=4][1]')
                row_text = (row.inner_text() if row.count() else el.inner_text()) or ''
                rows.append({'row': row if row.count() else el,
                             'nick': (el.inner_text() or '').strip(),
                             'row_text': row_text, 'fans': _parse_fans(row_text),
                             'dom_index': len(rows)})
            except Exception:
                continue

    if not rows:
        _dump_page(page, 'search_no_result', cid)
        raise SearchNoMatch(f'搜索 0 结果，昵称可能有误或号已注销: {name}'
                            + (f'（抖音号 {douyin_id}）' if douyin_id else ''))

    candidates = [{'dom_index': r['dom_index'], 'nick': r['nick'],
                   'douyin_id_matched': _row_has_douyin_id(r['row_text'], douyin_id),
                   'fans': r['fans']} for r in rows]
    log(f'  [Collect] 点击前候选(DOM顺序): {json.dumps(candidates, ensure_ascii=False)}')
    try:
        index, selected, reason = _select_result_row(
            rows, name, douyin_id, search_xhr=search_xhr)
    except SearchNoMatch:
        _dump_page(page, 'search_no_exact_match', cid)
        raise
    log(f'  [Collect] 选行({reason}): DOM第{index + 1}行 {selected["nick"]} '
        f'粉丝≈{selected["fans"]}')
    return selected['row'], selected['nick']


def _profile_xhr_identities(xhr_entries):
    """提取平台身份记录；搜索卡片/URL 参数不能冒充主页身份。

    aweme_id 继续支持广场/搜索记录，但仅供后续选行与主页昵称交叉筛选。
    account_douyin 只接受主页 /homePage/author/profile 的同字典真值，避免把
    其他搜索响应里的同名字段升级成主页证据。调用方还需用主页可见昵称筛选。
    """
    found = []
    seen_objects = set()

    def walk(value, url):
        if isinstance(value, (dict, list)):
            marker = id(value)
            if marker in seen_objects:
                return
            seen_objects.add(marker)
        if isinstance(value, dict):
            nickname = str(value.get('nickname') or '').strip()
            aweme_id = str(value.get('aweme_id') or '').strip()
            account_douyin = str(value.get('account_douyin') or '').strip()
            if nickname and aweme_id:
                found.append({'actual_douyin_id': aweme_id,
                              'actual_name': nickname, 'url': url,
                              'id_source': 'profile_xhr_aweme_id'})
            if nickname and account_douyin and '/homePage/author/profile' in url:
                found.append({'actual_douyin_id': account_douyin,
                              'actual_name': nickname, 'url': url,
                              'id_source': 'profile_xhr_account_douyin'})
            for child in value.values():
                walk(child, url)
        elif isinstance(value, list):
            for child in value:
                walk(child, url)

    for item in xhr_entries or []:
        if isinstance(item, dict) and 'body' in item:
            walk(item.get('body'), str(item.get('url') or ''))
    unique = {}
    for item in found:
        key = (_normalize_result_name(item['actual_name']),
               _normalize_result_name(item['actual_douyin_id']),
               item['id_source'])
        if key not in unique:
            unique[key] = item
    return list(unique.values())


def _visible_profile_douyin_id(head):
    """可见主页顶部的「抖音号：…」可作补充真源；不接受 URL 中的参数。"""
    lines = [line.strip() for line in str(head or '').split('\n') if line.strip()]
    for index, line in enumerate(lines[:100]):
        match = re.search(r'抖音号\s*[:：]?\s*([A-Za-z0-9_.-]+)', line)
        if match:
            return match.group(1)
        if re.fullmatch(r'抖音号\s*[:：]?', line) and index + 1 < len(lines):
            candidate = lines[index + 1]
            if re.fullmatch(r'[A-Za-z0-9_.-]+', candidate):
                return candidate
    return ''


def _verify_profile_identity(profile, name, picked_name, douyin_id, cid, xhr_bucket=None):
    """返回主页身份证据；同号改名可过，异号或缺少主页真源一律拒绝。"""
    normalized_name = _normalize_result_name(name)
    normalized_picked = _normalize_result_name(picked_name)
    normalized_id = _normalize_result_name(douyin_id)
    head = ''
    read_error = None
    actual_name = ''
    actual_id = ''
    id_source = ''
    evidence_urls = []
    for _ in range(20):
        try:
            if profile.is_closed():
                raise ProfileIdentityMismatch('浏览器页面已被关闭，无法核验达人身份')
            head = profile.evaluate(
                "() => (document.body.innerText || '').slice(0, 4000)") or ''
            read_error = None
        except ProfileIdentityMismatch:
            raise
        except Exception as exc:
            read_error = exc
            head = ''
        raw_lines = [line.strip() for line in head.split('\n') if line.strip()]
        lines = [_normalize_result_name(line) for line in raw_lines]
        visible = set(lines[:80])
        # 搜索卡片昵称只有同时出现在主页顶部，才可作为“改名后的昵称”候选。
        if normalized_picked and normalized_picked in visible:
            actual_name = picked_name.strip()
        elif normalized_name and normalized_name in visible:
            actual_name = name.strip()
        else:
            actual_name = ''

        xhr_matches = []
        if actual_name:
            normalized_actual = _normalize_result_name(actual_name)
            xhr_matches = [item for item in _profile_xhr_identities(xhr_bucket)
                           if _normalize_result_name(item['actual_name']) == normalized_actual]
        xhr_ids = {_normalize_result_name(item['actual_douyin_id']) for item in xhr_matches}
        visible_id = _visible_profile_douyin_id(head)
        if len(xhr_ids) == 1:
            actual_id = xhr_matches[0]['actual_douyin_id']
            id_source = xhr_matches[0]['id_source']
            evidence_urls = sorted({item['url'] for item in xhr_matches if item['url']})
            if visible_id and _normalize_result_name(visible_id) != next(iter(xhr_ids)):
                raise ProfileIdentityMismatch(
                    f'主页身份证据冲突：可见抖音号={visible_id}，平台 aweme_id={actual_id}')
        elif len(xhr_ids) > 1:
            raise ProfileIdentityMismatch(f'主页平台响应出现多个同名抖音号，身份未核验: {sorted(xhr_ids)}')
        elif visible_id:
            actual_id = visible_id
            id_source = 'profile_visible_douyin_id'
            evidence_urls = []
        else:
            actual_id = ''
            id_source = ''

        if actual_name and (not normalized_id or actual_id):
            break
        if len(head) > 1500 and not normalized_id:
            break
        time.sleep(1)

    shown = ' / '.join(line.strip() for line in head.split('\n') if line.strip())[:300]
    if not actual_name:
        _dump_page(profile, 'identity_mismatch', cid)
        detail = f'，读取异常={read_error}' if read_error else ''
        raise ProfileIdentityMismatch(
            f'搜索到的是「{shown}」，主页昵称无法核验（目标「{name}」）{detail}。'
            + ('' if douyin_id else '建议提供抖音号精准匹配。'))
    if normalized_id and not actual_id:
        _dump_page(profile, 'identity_unverified', cid)
        raise ProfileIdentityMismatch(
            f'主页身份未核验：「{actual_name}」的平台 aweme_id/account_douyin/可见抖音号均未读到，'
            '禁止用 URL、搜索卡片或请求回填冒充主页身份。')
    if normalized_id and _normalize_result_name(actual_id) != normalized_id:
        _dump_page(profile, 'identity_mismatch', cid)
        raise ProfileIdentityMismatch(
            f'主页身份不一致：目标抖音号={douyin_id}，主页「{actual_name}」抖音号={actual_id}，'
            f'来源={id_source}，不是目标达人。')

    independent_name = normalized_name and normalized_name != normalized_id
    if not normalized_id and independent_name and \
            _normalize_result_name(actual_name) != normalized_name:
        raise ProfileIdentityMismatch(
            f'主页昵称不一致：目标={name}，实际={actual_name}，可能是仿名/小号。')
    status = ('renamed' if independent_name
              and _normalize_result_name(actual_name) != normalized_name else 'matched')
    result = {
        'status': status,
        'requested_name': name,
        'requested_douyin_id': douyin_id,
        'actual_name': actual_name,
        'actual_douyin_id': actual_id,
        'id_source': id_source or 'profile_visible_nickname',
        'evidence_urls': evidence_urls,
    }
    log(f'  [Collect] 身份核验通过({status}): {actual_name} / {actual_id or "未提供抖音号"} '
        f'来源={result["id_source"]}')
    return result


def _verify_opened_profile(profile, name, picked_name, douyin_id, cid):
    """主页初次 XHR 可能早于监听器；重载一次只为取得可审计的身份真源。"""
    identity_xhr = []
    _attach_sniffer(profile, identity_xhr)
    try:
        profile.reload(timeout=60000, wait_until='domcontentloaded')
    except Exception as exc:
        log(f'  [Collect] 主页身份重载异常（继续读现有证据）: {str(exc)[:120]}')
    _human_sleep(2, 3)
    return _verify_profile_identity(
        profile, name, picked_name, douyin_id, cid, xhr_bucket=identity_xhr)


def self_pages(page):
    try:
        return [p.url for p in page.context.pages]
    except Exception:
        return []


def _list_tabs(page):
    """枚举达人主页实际存在的 tab。百应有两版布局（旧版6tab/新版场景分析版），
    固定清单会点空，必须以页面实际 tab 为准。"""
    try:
        container = page.locator('#daren-profile-main-tabs')
        if container.count() == 0:
            return []
        texts = container.first.inner_text(timeout=5000)
        tabs = []
        for t in (texts or '').split('\n'):
            t = t.strip()
            if 2 <= len(t) <= 8 and t not in tabs:
                tabs.append(t)
        return tabs
    except Exception:
        return []


def _click_tab(page, tab_name):
    """在 #daren-profile-main-tabs 容器内点击指定 tab。"""
    try:
        container = page.locator('#daren-profile-main-tabs')
        if container.count() == 0:
            container = page
        tab = container.get_by_text(tab_name, exact=True).first
        tab.wait_for(timeout=8000)
        return _robust_click(tab, f'tab:{tab_name}')
    except Exception as e:
        log(f'  [Collect] tab「{tab_name}」点击失败: {e}')
        return False


def _dom_snapshot(page):
    try:
        txt = page.evaluate("""() => {
            const m = document.querySelector('#daren-profile-main-tabs')
              || document.querySelector('main') || document.body;
            return (m.innerText || '').slice(0, %d);
        }""" % DOM_SNAP_LIMIT)
        return txt or ''
    except Exception:
        return ''


def _ensure_alive(page):
    """浏览器/页面中途被关（人手动关窗口等）时立即中断，避免带着残缺材料出报告。"""
    try:
        if page.is_closed():
            raise RuntimeError('浏览器页面已被关闭')
        if page.context.browser is None or not page.context.browser.is_connected():
            raise RuntimeError('浏览器已被关闭')
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f'浏览器连接异常: {e}')


# ─────────────────────────────── 视频拆解管线 ───────────────────────────────
# 客户/员工给达人 → 自动抓其播放量 TOP N 带货视频 → 下载 → 双路分析：
#   ① lark-cli 妙记转写口播文案（音频路）
#   ② glm-4v-plus 直接「看」视频画面（视觉路）
#   ③ glm-4.7 汇总两路材料 + 平台数据 → 出可复制拆解报告
VIDEO_TABLE_SQL = '''
CREATE TABLE IF NOT EXISTS talent_videos (
    id TEXT PRIMARY KEY,
    job_id TEXT DEFAULT '',
    talent_id TEXT DEFAULT '',
    talent_name TEXT DEFAULT '',
    rank INTEGER DEFAULT 0,
    title TEXT DEFAULT '',
    cover_url TEXT DEFAULT '',
    metrics TEXT DEFAULT '{}',
    source_url TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    transcript TEXT DEFAULT '',
    transcript_status TEXT DEFAULT '',
    visual_desc TEXT DEFAULT '',
    report TEXT DEFAULT '',
    product_name TEXT DEFAULT '',
    product_points TEXT DEFAULT '',
    selling_expr TEXT DEFAULT '',
    feedback TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    error TEXT DEFAULT '',
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
)'''
# 爆款拆解一期新增列（老库幂等迁移，见 _ensure_video_tables）
VIDEO_TABLE_NEW_COLS = ('product_name', 'product_points', 'selling_expr', 'feedback')
VIDEO_JOB_TABLE_SQL = '''
CREATE TABLE IF NOT EXISTS video_jobs (
    id TEXT PRIMARY KEY,
    talent_id TEXT DEFAULT '',
    talent_name TEXT DEFAULT '',
    top_n INTEGER DEFAULT 3,
    status TEXT DEFAULT 'running',
    stage TEXT DEFAULT '',
    error TEXT DEFAULT '',
    video_ids TEXT DEFAULT '[]',
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
)'''

_MEDIA_URLS = []
_media_lock = threading.Lock()
_media_sniff_on = False


def _ensure_video_tables():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(VIDEO_TABLE_SQL)
        conn.execute(VIDEO_JOB_TABLE_SQL)
        # 幂等迁移：老库补爆款拆解一期新列（CREATE TABLE IF NOT EXISTS 不会改已有表）
        existing = {row[1] for row in conn.execute('PRAGMA table_info(talent_videos)')}
        for col in VIDEO_TABLE_NEW_COLS:
            if col not in existing:
                conn.execute(f"ALTER TABLE talent_videos ADD COLUMN {col} TEXT DEFAULT ''")
        conn.commit()
    finally:
        conn.close()


def _vdb_insert(table, fields):
    _ensure_video_tables()
    fields = dict(fields)
    fields.setdefault('created_at', int(time.time() * 1000))
    fields.setdefault('updated_at', fields['created_at'])
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(
            f'INSERT INTO {table} ({",".join(fields)}) VALUES ({",".join("?" * len(fields))})',
            tuple(fields.values()))
        conn.commit()
    finally:
        conn.close()


def _vdb_update(table, rid, **fields):
    if not fields:
        return
    _ensure_video_tables()
    fields['updated_at'] = int(time.time() * 1000)
    cols = ', '.join(f'{k} = ?' for k in fields)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(f'UPDATE {table} SET {cols} WHERE id = ?', (*fields.values(), rid))
        conn.commit()
    finally:
        conn.close()


def _media_sniffer_on(ctx):
    """context 级媒体请求嗅探（只需挂一次）。"""
    global _media_sniff_on
    if _media_sniff_on:
        return

    def _on(req):
        u = req.url
        if any(k in u for k in ('.mp4', '.m3u8', '/video/', 'media-')):
            with _media_lock:
                _MEDIA_URLS.append(u)

    ctx.on('request', _on)
    _media_sniff_on = True


def _parse_cn_num(s):
    """'3,411' / '1.2万' / '8900' → int"""
    s = str(s or '').replace(',', '').strip()
    m = re.match(r'^(\d+(?:\.\d+)?)(万|[wW])?', s)
    if not m:
        return 0
    n = float(m.group(1))
    if m.group(2):
        n *= 10000
    return int(n)


def _parse_cn_amount(s):
    """金额文案 → 元（float）：'100万' → 1e6；'5000' → 5000；解析不出 → 0。"""
    s = str(s or '').replace(',', '').strip()
    m = re.match(r'^(\d+(?:\.\d+)?)(万|亿)?', s)
    if not m:
        return 0.0
    n = float(m.group(1))
    if m.group(2) == '万':
        n *= 10000
    elif m.group(2) == '亿':
        n *= 100000000
    return n


def _parse_gmv_text(s):
    """结算额文案 → (件数, 金额中位数元)。
    '192件；¥100万-¥250万' → (192, 1750000.0)；'-' / '' → (0, 0)。"""
    s = str(s or '').strip()
    if not s or s == '-':
        return 0, 0.0
    pieces = 0
    m = re.search(r'(\d+)\s*件', s)
    if m:
        pieces = int(m.group(1))
    amt = 0.0
    rng = re.search(r'¥\s*([\d.,]+(?:万|亿)?)\s*-\s*¥?\s*([\d.,]+(?:万|亿)?)', s)
    if rng:
        lo = _parse_cn_amount(rng.group(1))
        hi = _parse_cn_amount(rng.group(2))
        amt = (lo + hi) / 2
    return pieces, amt


# 观看 50% + 点赞 15% + 评论 15% + 结算 20%（金额优先、件数次之）。
# 2026-11-04 实测：洁洁 6 条视频观看人数全挤在 12–18，单看观看 ≈ 随机选，
# 必须多指标加权才挑得出真正表现好的。
TEARDOWN_RANK_WEIGHTS = {'plays': 0.5, 'likes': 0.15, 'comments': 0.15, 'gmv': 0.2}


def _minmax(values):
    """池内 min-max 归一到 [0,1]；全相同（含全 0）⇒ 全 0（零区分度，如实）。"""
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi <= lo:
        return [0.0] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def _teardown_rank_scores(rows):
    """多指标加权排序分（纯函数）：返回与 rows 等长的 float 列表。
    维度在池内无区分度（全相同/全空）⇒ 该维度对所有人都是 0 ⇒ 权重自然失效，
    不造假区分。"""
    if not rows:
        return []
    plays = [_parse_cn_num(r.get('plays')) for r in rows]
    likes = [_parse_cn_num(r.get('likes')) for r in rows]
    comments = [_parse_cn_num(r.get('comments')) for r in rows]
    gmvs = []
    for r in rows:
        pieces, amt = _parse_gmv_text(r.get('gmv'))
        gmvs.append(amt if amt > 0 else float(pieces))
    w = TEARDOWN_RANK_WEIGHTS
    np_ = _minmax([float(v) for v in plays])
    nl = _minmax([float(v) for v in likes])
    nc = _minmax([float(v) for v in comments])
    ng = _minmax(gmvs)
    return [w['plays'] * np_[i] + w['likes'] * nl[i] + w['comments'] * nc[i]
            + w['gmv'] * ng[i] for i in range(len(rows))]


def _extract_video_rows(page):
    """视频详情 tab（auxo-table 布局，列可配：用表头映射取列）→ [视频项]。
    视频行特征：首列含发布日期 \\d{4}/\\d{2}/\\d{2}。"""
    raw = page.evaluate("""() => {
      const anchor = document.querySelector('#daren-profile-main-tabs');
      // main-tabs 只含 tab 标签，内容渲染器是其兄弟容器 → 以父级为 root
      const root = (anchor && anchor.parentElement) || document;
      const dbg = {layout: '', heads: []};
      // 定位视频列表所在的「最小」表格容器（含 视频信息+播放量 文本）
      let wrap = null;
      root.querySelectorAll('div[class*="auxo-table"], div[class*="table-wrapper"]').forEach(w => {
        const t = w.innerText || '';
        if (!t.includes('视频信息') || !t.includes('播放量')) return;
        if (!wrap || wrap.contains(w)) wrap = w;   // 取最小的匹配容器
      });
      if (!wrap) {
        // 兜底：直接拿全部行（靠日期过滤）
        wrap = root;
      }
      let heads = Array.from(wrap.querySelectorAll('.auxo-table-thead .auxo-table-cell, .auxo-table-head .auxo-table-cell'))
        .map(h => (h.innerText || '').trim()).filter(Boolean);
      if (!heads.length) {
        const first = wrap.querySelector('.auxo-table-row');
        if (first && (first.innerText || '').includes('视频信息')) {
          heads = Array.from(first.querySelectorAll('.auxo-table-cell')).map(h => (h.innerText || '').trim());
        }
      }
      dbg.heads = heads.slice(0, 12);
      const idxOf = k => heads.findIndex(h => h.includes(k));
      const iTitle = Math.max(0, idxOf('视频信息'));
      const map = {plays: idxOf('播放量'), interact: idxOf('互动率'), gmv: idxOf('结算额'),
                   gpm: idxOf('GPM'), likes: idxOf('点赞'), comments: idxOf('评论'),
                   shares: idxOf('转发'), goods: idxOf('带货商品')};
      const out = [];
      wrap.querySelectorAll('.auxo-table-row').forEach((tr) => {
        const cells = Array.from(tr.querySelectorAll('.auxo-table-cell')).map(td => (td.innerText || '').trim());
        if (cells.length < 3) return;
        const t0 = cells[iTitle] || '';
        if (!/\\d{4}\\/\\d{2}\\/\\d{2}/.test(t0)) return;   // 只留视频行（含发布日期）
        const img = tr.querySelector('img');
        const cover = img ? (img.currentSrc || img.src || img.dataset.src || '') : '';
        const pick = i => (i >= 0 && i < cells.length ? cells[i] : '');
        const k = out.length;
        tr.setAttribute('data-tearank', String(k));   // 给行打标，点击阶段直接用
        out.push({index: k, title: t0.slice(0, 200), cover: cover, cells: cells,
          plays: pick(map.plays), interact: pick(map.interact), gmv: pick(map.gmv),
          gpm: pick(map.gpm), likes: pick(map.likes), comments: pick(map.comments),
          shares: pick(map.shares)});
      });
      dbg.layout = 'auxo-table:' + out.length;
      return {rows: out.slice(0, 30), dbg: dbg};
    }""")
    dbg = (raw or {}).get('dbg') or {}
    log(f'  [Teardown] 视频列表布局={dbg.get("layout")} 表头={dbg.get("heads")}')
    items = []
    for r in (raw or {}).get('rows') or []:
        cells = r.get('cells') or []
        items.append({
            'index': r.get('index', 0),
            'title': r.get('title') or '',
            'cover': r.get('cover') or '',
            'plays': r.get('plays') or '', 'interact': r.get('interact') or '',
            'gmv': r.get('gmv') or '', 'gpm': r.get('gpm') or '',
            'likes': r.get('likes') or '', 'comments': r.get('comments') or '',
            'shares': r.get('shares') or '',
            'cells': cells, 'layout': 'auxo-table',
        })
    return items


def _open_video_history(profile):
    """百应 2026-11 改版：「视频详情」tab 取消，「历史内容」卡直接挂在达人主页
    （概览页可见，含 视频/直播/图文 子切换 + 只看带货视频 勾选 + 卡片列表）。
    无需点任何 tab：定位容器 → 滚进视口触发渲染 → 验证可见。返回是否成功。"""
    try:
        ok = False
        for _ in range(3):
            ok = profile.evaluate("""() => {
              const wrap = document.querySelector(
                '[class*="index-module__history-content___"]');
              if (!wrap) return false;
              wrap.scrollIntoView({block: 'center'});
              const st = getComputedStyle(wrap);
              return st.display !== 'none' && st.visibility !== 'hidden';
            }""")
            if ok:
                break
            # 卡懒渲染/不在 DOM：滚到底触发加载后再试
            profile.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            _human_sleep(1.5, 2.5)
        log(f'  [Teardown] 新版「历史内容」卡可见={ok}')
        return bool(ok)
    except Exception as e:
        log(f'  [Teardown] 打开新版视频历史失败: {e}')
        return False


def _open_history_subtab(profile, label):
    """百应 2026-11 改版：「历史内容」卡内的 视频/直播/图文 子切换。
    以「只看带货视频」勾选项为锚定位卡根，再点卡内文本恰为 label 的叶子元素。
    用于采集链路拿「直播」明细（视频子tab默认激活，可直接抽）。"""
    try:
        ok = profile.evaluate("""(args) => {
          const label = args.label;
          const anchor = Array.from(document.querySelectorAll('*')).find(
            el => el.children.length === 0 &&
                  (el.textContent || '').trim() === '只看带货视频');
          if (!anchor) return false;
          const card = anchor.closest('[class*="live-board-v2"]')
                    || anchor.closest('[class*="content-box"]');
          if (!card) return false;
          const tabs = Array.from(card.querySelectorAll('*')).filter(
            el => el.children.length === 0 &&
                  (el.textContent || '').trim() === label);
          if (!tabs.length) return false;
          tabs[0].click();
          return true;
        }""", {'label': label})
        log(f'  [Collect] 历史内容子切换「{label}」={bool(ok)}')
        return bool(ok)
    except Exception as e:
        log(f'  [Collect] 打开历史内容子切换「{label}」失败: {e}')
        return False


def _extract_video_cards(page):
    """百应 2026-11 改版后的「历史内容」卡布局（达人主页直接可见的卡片列表）。
    与 _extract_video_rows 返回结构一致，下游（排序/点击/落库）共用。
    指标映射：plays=观看人数、likes=点赞数、comments=评论数、gmv=结算额；
    新布局无 播放量/GPM/互动率/转发 ⇒ 如实留空。"""
    raw = page.evaluate("""() => {
      const wrap = document.querySelector('[class*="index-module__history-content___"]');
      if (!wrap) return {rows: [], dbg: {layout: 'no-history-content'}};
      const LABELS = {'观看人数': 'plays', '点赞数': 'likes',
                      '评论数': 'comments', '结算额': 'gmv'};
      const out = [];
      const cards = Array.from(
        wrap.querySelectorAll('[class*="index-module__history-content-item___"]'));
      cards.forEach((card) => {
        const t = card.textContent || '';
        if (!t.includes('发布时间')) return;
        if (!/发布时间[:：]\\s*\\d{4}-\\d{2}-\\d{2}/.test(t)) return;
        const fields = {plays: '', likes: '', comments: '', gmv: ''};
        Object.keys(LABELS).forEach((lab) => {
          const labEl = Array.from(card.querySelectorAll('div')).find(
            d => (d.textContent || '').trim() === lab && d.children.length === 0);
          if (!labEl || !labEl.parentElement) return;
          const valEl = labEl.parentElement.firstElementChild;
          fields[LABELS[lab]] = valEl ? (valEl.textContent || '').trim() : '';
        });
        const cd = card.querySelector('[class*="index-module__content-data___"]');
        let title = '';
        if (cd && cd.firstElementChild) {
          title = (cd.firstElementChild.textContent || '').trim();
        }
        const img = card.querySelector('img');
        const cover = img ? (img.currentSrc || img.src || '') : '';
        const k = out.length;
        card.setAttribute('data-tearank', String(k));   // 点击阶段用
        out.push({index: k, title: title.slice(0, 200), cover: cover,
          plays: fields.plays, likes: fields.likes,
          comments: fields.comments, gmv: fields.gmv});
      });
      return {rows: out.slice(0, 30),
              dbg: {layout: 'history-cards:' + out.length}};
    }""")
    dbg = (raw or {}).get('dbg') or {}
    log(f'  [Teardown] 视频列表布局={dbg.get("layout")}')
    items = []
    for r in (raw or {}).get('rows') or []:
        items.append({
            'index': r.get('index', 0),
            'title': r.get('title') or '',
            'cover': r.get('cover') or '',
            'plays': r.get('plays') or '', 'interact': '',
            'gmv': r.get('gmv') or '', 'gpm': '',
            'likes': r.get('likes') or '', 'comments': r.get('comments') or '',
            'shares': '', 'cells': [], 'layout': 'history-cards',
        })
    return items


def _extract_tab_table_rows(page, marker: str, require_date: bool = True):
    """通用 auxo-table 抓行：视频详情/直播详情等明细 tab → [{cells:[...], title}]。
    marker 用于定位包含该文本的最小表格容器。
    require_date=True（默认，视频/直播明细）：行首列含日期才保留（滤掉表头/汇总行）；
    require_date=False（商品明细）：首列是商品名不是日期，只滤表头短行。"""
    raw = page.evaluate("""(args) => {
      const marker = args.marker, requireDate = args.requireDate;
      const anchor = document.querySelector('#daren-profile-main-tabs');
      const root = (anchor && anchor.parentElement) || document;
      let wrap = null;
      root.querySelectorAll('div[class*="auxo-table"], div[class*="table-wrapper"]').forEach(w => {
        const t = w.innerText || '';
        if (!t.includes(marker)) return;
        if (!wrap || wrap.contains(w)) wrap = w;
      });
      if (!wrap) return {rows: [], layout: 'no-table'};
      const out = [];
      wrap.querySelectorAll('.auxo-table-row').forEach((tr) => {
        const cells = Array.from(tr.querySelectorAll('.auxo-table-cell'))
          .map(td => (td.innerText || '').trim()).filter(c => c !== '');
        if (cells.length < 3) return;
        if (requireDate && !/\\d{4}\\/\\d{2}\\/\\d{2}/.test(cells[0])) return;
        out.push({title: cells[0].slice(0, 150), cells: cells.slice(0, 10)});
      });
      return {rows: out.slice(0, 30), layout: 'auxo-table:' + out.length};
    }""", {'marker': marker, 'requireDate': bool(require_date)})
    rows = []
    for r in (raw or {}).get('rows') or []:
        rows.append({'title': r.get('title') or '', 'cells': r.get('cells') or []})
    return rows


def _lark_json(args, timeout=180):
    """调 lark-cli，解析其 stdout 里的第一个完整 JSON 对象。"""
    env = dict(os.environ)
    env['PATH'] = env.get('PATH', '') + ':/opt/homebrew/bin'
    out = subprocess.run([LARK_CLI] + args, capture_output=True, text=True,
                         timeout=timeout, env=env, cwd=str(PROD_DIR))
    txt = (out.stdout or '') + '\n' + (out.stderr or '')
    i = txt.find('{')
    if i < 0:
        raise RuntimeError(f'lark-cli 无 JSON 输出: {txt[:200]}')
    seg = _balanced_json(txt[i:])
    if not seg:
        raise RuntimeError(f'lark-cli JSON 解析失败: {txt[:200]}')
    return json.loads(seg)


def _clean_transcript(raw):
    lines = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith('Keywords:') or re.match(r'^\d{4}-\d{2}-\d{2} ', ln):
            continue
        ln = re.sub(r'^Speaker \d+\s+\d{2}:\d{2}:\d{2}(\.\d+)?\s*', '', ln)
        if ln:
            lines.append(ln)
    return '\n'.join(lines)[:4000]


def _transcribe(video_path, title):
    """飞书妙记转写口播文案。返回 (text, status, err)。"""
    name = (re.sub(r'[^\w\u4e00-\u9fff]+', '_', title)[:40] or 'teardown') + '.mp4'
    try:
        up = _lark_json(['drive', '+upload', '--file', str(video_path), '--name', name], timeout=300)
        ft = (up.get('data') or {}).get('file_token')
        if not ft:
            return '', 'failed', 'drive upload 无 file_token'
        mu = _lark_json(['minutes', '+upload', '--file-token', ft], timeout=120)
        token = (mu.get('data') or {}).get('minute_token') or ''
        if not token:
            url = (mu.get('data') or {}).get('minute_url') or ''
            token = url.rstrip('/').split('/')[-1]
        if not token:
            return '', 'failed', 'minutes +upload 无 minute_token'
        tfile = PROD_DIR / 'minutes' / token / 'transcript.txt'
        text = ''
        for _ in range(6):
            time.sleep(15)
            _lark_json(['vc', '+notes', '--minute-tokens', token], timeout=180)
            if tfile.is_file():
                raw = tfile.read_text(encoding='utf-8', errors='ignore')
                text = _clean_transcript(raw)
                if text:
                    break
        if not text:
            return '', 'failed', '转写超时或为空（可能纯音乐无语音）'
        return text, 'ok', ''
    except Exception as e:
        return '', 'failed', f'{type(e).__name__}: {e}'[:300]


def _vision_watch(video_path, talent_name, item):
    """glm-4v-plus 直接看整条视频，返回画面描述。返回 (desc, err)。
    主模型 429/失败时降级 kimi → minimax M3（套餐含视频输入，video_url 直传）。"""
    try:
        size = os.path.getsize(str(video_path))
        if size > 50 * 1024 * 1024:
            return '', f'视频 {size // 1048576}MB 超 50MB 上限，跳过画面分析'
        import base64
        b64 = base64.b64encode(Path(video_path).read_bytes()).decode()
        prompt = (
            f'你是短视频带货拆解专家。这是抖音达人「{talent_name}」的一条带货视频'
            f'（播放量 {item.get("plays") or "-"}，点赞 {item.get("likes") or "-"}）。'
            '请仔细看完整条视频后，用中文 300 字以内客观描述：\n'
            '1) 前 3 秒画面是什么（钩子形式）；2) 全程拍了什么（场景/人物/产品/动作）；\n'
            '3) 卖点用什么方式呈现的（口播/字幕/演示/顾客反应）；4) 有没有字幕/花字/价格贴片，什么样式；\n'
            '5) 结尾怎么收的、有没有引导动作。只描述你真实看到的，不要编造。')
        parts = [{'type': 'video_url',
                  'video_url': {'url': f'data:video/mp4;base64,{b64}'}}]
        err = ''
        # ★ 2026-10-18 老大拍板: 智谱已去掉, 直接 kimi → minimax（M3 套餐含视频输入）
        # ★ 2026-10-22：环从 4 元组改为 dict（唯一事实来源）
        for ring in _fallback_cfgs():
            fbase, fkey = ring['base'], ring['key']
            fmodel, ftemp = ring['model'], ring.get('temp', 1.0)
            try:
                desc = _vision_chat(fbase, fkey, fmodel, prompt, parts, ftemp)
                if desc.strip():
                    log(f'  [LLM] 视频画面经 {fmodel} 完成')
                    return desc.strip()[:3000], ''
            except Exception as e:
                err = f'{fmodel}: {str(e)[:150]}'
                log(f'  [LLM] 视频画面 {fmodel} 失败: {err}')
        return '', err or '全部降级模型失败'
    except Exception as e:
        return '', f'{type(e).__name__}: {e}'[:300]


def _teardown_report(talent_name, item, transcript, visual_desc):
    """glm-4.7 汇总两路材料 → 可复制拆解报告。"""
    prompt = f"""你是短视频带货拆解专家。基于以下三路材料，产出一份可直接给商务团队参考的「带货视频拆解报告」(Markdown)。

【达人】{talent_name}
【平台数据】播放量 {item.get('plays') or '-'} | 互动率 {item.get('interact') or '-'} | 单视频结算额 {item.get('gmv') or '-'} | 视频GPM {item.get('gpm') or '-'} | 赞 {item.get('likes') or '-'} / 评 {item.get('comments') or '-'} / 转 {item.get('shares') or '-'}
【口播转写】{(transcript or '(无语音，纯音乐/无人声)')[:1500]}
【画面描述(glm-4v-plus 实看)】{(visual_desc or '(画面分析失败)')[:1500]}

报告必须包含:
## 产品露出
## 产品卖点(客观属性)
## 卖点表达(达人话术)
## 钩子(前3秒)
## 口播文案骨架
## 节奏与剪辑
## 字幕与包装
## 结尾引导
## 可复制清单(表格: 元素 | 怎么抄)
## 数据诊断(播放量/互动率/GPM 哪里强哪里弱，直说)

三节新内容的严格口径（两列不许混）:
- ## 产品露出: 视频里实际出现/讲的是什么产品，一句话说清（品名+品类），认不出就写「未明确露出」。
- ## 产品卖点(客观属性): 只写产品**本身有什么**——材质/功能/规格/适用人群/认证。
  ✅ 正确示例: 「316不锈钢内胆」「500ml 大容量」「母婴级材质，可装热水」
  ❌ 错误示例（这是话术，不是属性）: 「办公室姐妹听我一句」
- ## 卖点表达(达人话术): 只写**达人怎么讲**这个卖点——场景+话术+情绪+钩子。
  ✅ 正确示例: 「办公室姐妹听我一句，这杯子放包里从来不漏——我摔过三次都没撒」
  ❌ 错误示例（这是属性，不是话术）: 「杯子密封性好」
- 要求: 只基于给定材料推理，标注不确定处；数据弱就直说弱；总长度 800 字内，清单具体可执行。"""
    try:
        return llm_chat_fb([{'role': 'user', 'content': prompt}], max_tokens=2500,
                           timeout=180, truncate_chars=25000,
                           site=llm_usage.SITE_WORKER_REPORT)
    except Exception as e:
        return f'(拆解报告生成失败: {e})'


# 报告 md 里的结构化节 → talent_videos 新列。解析失败留空不炸（报告仍可读）。
_TEARDOWN_SECTION_MAP = (
    ('product_name', '产品露出'),
    ('product_points', '产品卖点'),
    ('selling_expr', '卖点表达'),
)


def _parse_teardown_sections(report):
    """从拆解报告 md 解析三节结构化内容。缺节/解析失败 ⇒ 该列留空字符串。"""
    out = {col: '' for col, _ in _TEARDOWN_SECTION_MAP}
    if not report or not isinstance(report, str):
        return out
    # 按 ## 标题切段，标题匹配允许括号注释：(客观属性)/(达人话术) 等
    parts = re.split(r'\n(?=##\s)', report)
    for col, kw in _TEARDOWN_SECTION_MAP:
        for part in parts:
            head = part.split('\n', 1)[0]
            if head.lstrip('#').strip().startswith(kw):
                body = part.split('\n', 1)[1] if '\n' in part else ''
                out[col] = body.strip()[:4000]
                break
    return out


def _capture_one_video(profile, vid, dom_index, item, talent_name):
    """点开一个视频行 → 嗅探源地址 → 下载 → 转写 → 看画面 → 报告。"""
    _vdb_update('talent_videos', vid, status='downloading')
    with _media_lock:
        before = len(_MEDIA_URLS)

    clicked = False
    sels = (f'[data-tearank="{dom_index}"] img',
            f'[data-tearank="{dom_index}"] .auxo-table-cell >> nth=0')
    # 新卡片布局下 Playwright 常规点击总卡在 actionability 检查（~8s 超时才降级
    # force，每次白等）⇒ 先走 JS click（React 事件委托，立即触发），不行再回退原链。
    try:
        clicked = bool(profile.evaluate("""(sel) => {
          const el = document.querySelector(sel);
          if (!el) return false;
          el.scrollIntoView({block: 'center'});
          el.click();
          return true;
        }""", f'[data-tearank="{dom_index}"] img'))
    except Exception:
        clicked = False
    if not clicked:
        for sel in sels:
            try:
                el = profile.locator(sel).first
                if el.count() > 0 and el.is_visible():
                    if _robust_click(el, f'video-row-{dom_index}'):
                        clicked = True
                        break
            except Exception:
                continue
    if not clicked:
        raise RuntimeError('视频行点击失败')

    # 等抽屉/播放层出现（百应「历史内容」卡点击封面后抽屉有加载过程，实测偶发 >10s）
    try:
        profile.wait_for_selector(
            '[role="dialog"] video, [role="dialog"], video',
            timeout=10000, state='attached')
    except Exception:
        pass

    src = ''
    for attempt in range(4):
        _human_sleep(5, 7)
        try:
            srcs = profile.evaluate("""() => Array.from(document.querySelectorAll('video'))
                .map(v => v.src || (v.querySelector('source')||{}).src || '').filter(Boolean)""")
        except Exception:
            srcs = []
        with _media_lock:
            fresh = [u for u in _MEDIA_URLS[before:] if 'mime_type=video_mp4' in u or '.mp4' in u]
        src = (srcs[0] if srcs else (fresh[-1] if fresh else ''))
        if src:
            break
        if attempt < 3:
            # 有 <video> 但没源 = 懒加载未触发：补点一下播放区（readyState=0 才点，防误暂停）
            try:
                profile.evaluate("""() => {
                  const v = document.querySelector('video');
                  if (v && v.readyState === 0) { v.click(); }
                }""")
            except Exception:
                pass
    if not src:
        # 现场留存：点击后拿不到视频源 = 平台播放层改版（抽屉结构/懒加载/MSE blob），
        # 不留 DOM 只能瞎猜（2026-11-04 百应「历史内容」卡改版实锤过一次）
        try:
            diag = profile.evaluate("""() => ({
              videos: Array.from(document.querySelectorAll('video')).map(
                v => (v.src || '').slice(0, 200)),
              dialogs: document.querySelectorAll(
                '[role="dialog"], [class*="drawer"], [class*="modal"]').length,
              url: location.href,
            })""")
            log(f'  [Teardown] {vid} 无视频源诊断: {diag}')
        except Exception:
            pass
        _dump_page(profile, f'no_video_src_{dom_index}', vid)
        raise RuntimeError('未嗅探到视频源地址')

    resp = profile.context.request.get(src, headers={'Referer': 'https://buyin.jinritemai.com/'},
                                        timeout=120000)
    body = resp.body()
    if not body or len(body) < 10000:
        raise RuntimeError(f'下载内容异常 {len(body)}B')
    safe_name = re.sub(r'[^\w\u4e00-\u9fff]+', '_', talent_name)[:20] or 'talent'
    path = VIDEOS_DIR / f'{vid}_{safe_name}.mp4'
    path.write_bytes(body)
    try:
        profile.keyboard.press('Escape')
    except Exception:
        pass
    _human_sleep(0.8, 1.5)
    _vdb_update('talent_videos', vid, status='transcribing',
                source_url=src[:500], local_path=str(path))

    transcript, tstatus, terr = _transcribe(path, item.get('title') or vid)
    _vdb_update('talent_videos', vid, transcript=transcript, transcript_status=tstatus,
                error=terr)

    _vdb_update('talent_videos', vid, status='watching')
    visual_desc, verr = _vision_watch(path, talent_name, item)
    if verr:
        log(f'  [Teardown] {vid} 画面分析跳过: {verr}')
    _vdb_update('talent_videos', vid, visual_desc=visual_desc)

    _vdb_update('talent_videos', vid, status='analyzing')
    report = _teardown_report(talent_name, item, transcript, visual_desc)
    _vdb_update('talent_videos', vid, status='done', report=report,
                **_parse_teardown_sections(report))


def teardown_pipeline(job_id, talent_id, name, douyin_id, top_n=3):
    """视频拆解主流程：搜达人 → 视频详情 tab → 播放量 TOP N → 逐条下载+双路分析。"""
    with BROWSER.lock:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        _media_sniffer_on(page.context)
        _vdb_update('video_jobs', job_id, stage='打开达人主页')
        profile, profile_name, profile_identity = _search_and_open(page, name, douyin_id, job_id)
        _human_sleep(3, 5)
        _check_login_state(profile)
        talent_name = profile_name or name

        _vdb_update('video_jobs', job_id, stage='读取视频详情 tab')
        rows = []
        if _open_video_history(profile):
            # 百应 2026-11 改版：「视频详情」tab 没了，列表改挂主页「历史内容」卡
            _human_sleep(1.5, 2.5)
            for _ in range(3):
                _ensure_alive(profile)
                profile.mouse.wheel(0, 1500)
                _human_sleep(1.2, 2.0)
            rows = _extract_video_cards(profile)
        if not rows:
            # 回退旧版布局：个别账号可能仍是 auxo-table 版「视频详情」tab
            log('  [Teardown] 新版卡片解析 0 行，回退旧版「视频详情」tab')
            if not _click_tab(profile, '视频详情'):
                # 现场留存：tab 点击失败多半是平台改版（tab 文案/容器变更），
                # 不留存 DOM 就只能瞎猜（2026-11-04 百应改版实锤过一次）
                _dump_page(profile, 'tab_video_detail', job_id)
                raise RuntimeError('视频详情 tab 点击失败')
            _human_sleep(2.5, 3.5)
            for _ in range(3):
                _ensure_alive(profile)
                profile.mouse.wheel(0, 1500)
                _human_sleep(1.2, 2.0)
            rows = _extract_video_rows(profile)
        if not rows:
            _dump_page(profile, 'no_video_rows', job_id)
            raise RuntimeError('视频详情 tab 未解析到视频列表（页面结构可能变化，现场已留存）')
        scores = _teardown_rank_scores(rows)
        order = sorted(range(len(rows)), key=lambda i: (-scores[i], i))
        # 分数随行一起重排，保持行↔分对应（重排后 rows[i] 的分数是 sorted_scores[i]）
        rows = [rows[i] for i in order]
        sorted_scores = [scores[i] for i in order]
        for r in rows:
            r['plays_n'] = _parse_cn_num(r.get('plays'))
        picked = rows[:max(1, min(top_n, len(rows)))]
        log(f'[Teardown] {job_id} 解析到 {len(rows)} 条视频（多指标加权排序），'
            f'取 TOP{len(picked)}: '
            + ' | '.join(f"{r.get('title', '')[:12]}(分{sorted_scores[i]:.2f}/播{r['plays_n']})"
                         for i, r in enumerate(picked)))

        _vdb_update('video_jobs', job_id, stage=f'逐条处理 TOP{len(picked)} 视频')
        video_ids = []
        for rank, item in enumerate(picked, 1):
            vid = f"vid_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
            video_ids.append(vid)
            _vdb_insert('talent_videos', {
                'id': vid, 'job_id': job_id, 'talent_id': talent_id,
                'talent_name': talent_name, 'rank': rank,
                'title': item.get('title', ''), 'cover_url': item.get('cover', ''),
                'metrics': json.dumps({
                    'plays': item.get('plays'), 'interact': item.get('interact'),
                    'gmv': item.get('gmv'), 'gpm': item.get('gpm'),
                    'likes': item.get('likes'), 'comments': item.get('comments'),
                    'shares': item.get('shares'),
                }, ensure_ascii=False),
                'status': 'pending',
            })
            _ensure_alive(profile)
            try:
                log(f'[Teardown] {job_id} 第{rank}条 (DOM行{item["index"]}) 播放{item.get("plays")}')
                _capture_one_video(profile, vid, item['index'], item, talent_name)
            except Exception as e:
                err = f'{type(e).__name__}: {e}'[:300]
                log(f'[Teardown] {vid} 失败: {err}')
                _vdb_update('talent_videos', vid, status='failed', error=err)
                try:
                    profile.keyboard.press('Escape')
                except Exception:
                    pass
                _human_sleep(1.0, 2.0)

        done_n = 0
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        try:
            done_n = conn.execute(
                "SELECT COUNT(*) FROM talent_videos WHERE job_id = ? AND status = 'done'",
                (job_id,)).fetchone()[0]
        finally:
            conn.close()
        _vdb_update('video_jobs', job_id,
                    video_ids=json.dumps(video_ids, ensure_ascii=False),
                    stage='完成' if done_n else '全部失败')
        if not done_n:
            raise RuntimeError(f'TOP{len(picked)} 条视频全部处理失败')


def _run_teardown_job(row):
    job_id = row['job_id']
    log(f'[Teardown] 任务 {job_id} 开始: {row.get("name")} TOP{row.get("top_n", 3)}')
    try:
        teardown_pipeline(job_id, row.get('talent_id', ''), row['name'],
                          row.get('douyin_id', ''), row.get('top_n', 3))
        _vdb_update('video_jobs', job_id, status='done', stage='完成')
        log(f'[Teardown] 任务 {job_id} 完成')
    except NeedLogin as e:
        _vdb_update('video_jobs', job_id, status='failed',
                    error=f'百应登录态失效，需在浏览器窗口重新扫码登录: {e}')
    except Exception as e:
        err = f'{type(e).__name__}: {e}'[:400]
        log(f'[Teardown] 任务 {job_id} 失败: {err}')
        _vdb_update('video_jobs', job_id, status='failed', error=err)


def teardown_url_pipeline(job_id, url):
    """直链视频拆解：打开链接 → 嗅探/提取视频源 → 下载 → 转写 → 看画面 → 拆解报告。
    给达人机器人用：客户发任意抖音视频链接，无需百应页面有该达人数据。"""
    with BROWSER.lock:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        _media_sniffer_on(page.context)
        _vdb_update('video_jobs', job_id, stage='打开视频链接')
        page.goto(url, timeout=60000, wait_until='domcontentloaded')
        _human_sleep(5, 8)
        final_url = page.url
        try:
            title = (page.title() or '').strip()
        except Exception:
            title = ''
        title = re.sub(r'[【\[].*?[\]】]', '', title).split('-')[0].strip()[:60] or '视频'

        vid = f"vid_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        item = {'plays': '', 'interact': '', 'gmv': '', 'gpm': '',
                'likes': '', 'comments': '', 'shares': ''}
        _vdb_insert('talent_videos', {
            'id': vid, 'job_id': job_id, 'talent_id': '', 'talent_name': title,
            'rank': 1, 'title': title, 'cover_url': '',
            'metrics': json.dumps(item, ensure_ascii=False),
            'status': 'pending', 'source_url': final_url[:500],
        })
        try:
            with _media_lock:
                before = len(_MEDIA_URLS)
            src = ''
            for _ in range(4):
                _ensure_alive(page)
                _human_sleep(4, 6)
                try:
                    srcs = page.evaluate("""() => Array.from(document.querySelectorAll('video'))
                        .map(v => v.src || (v.querySelector('source')||{}).src || '').filter(Boolean)""")
                except Exception:
                    srcs = []
                srcs = [s for s in (srcs or []) if not str(s).startswith('blob:')]
                with _media_lock:
                    fresh = [u for u in _MEDIA_URLS[before:]
                             if 'mime_type=video_mp4' in u or '.mp4' in u]
                # 抖音 web 播放器是 blob:MSE，真实 mp4 要走网络嗅探；嗅探优先，DOM src 兜底
                src = (fresh[-1] if fresh else (srcs[0] if srcs else ''))
                if src:
                    break
            if not src:
                raise RuntimeError('未找到视频源地址（页面可能要求登录或链接已失效）')
            resp = page.context.request.get(
                src, headers={'Referer': 'https://www.douyin.com/'}, timeout=120000)
            body = resp.body()
            if not body or len(body) < 10000:
                raise RuntimeError(f'下载内容异常 {len(body)}B')
            path = VIDEOS_DIR / f'{vid}_direct.mp4'
            path.write_bytes(body)
            _vdb_update('talent_videos', vid, status='downloading', local_path=str(path))

            transcript, tstatus, terr = _transcribe(path, title)
            _vdb_update('talent_videos', vid, transcript=transcript,
                        transcript_status=tstatus, error=terr)

            _vdb_update('talent_videos', vid, status='watching')
            visual_desc, verr = _vision_watch(path, title, item)
            if verr:
                log(f'  [TeardownURL] {vid} 画面分析跳过: {verr}')
            _vdb_update('talent_videos', vid, visual_desc=visual_desc)

            _vdb_update('talent_videos', vid, status='analyzing')
            report = _teardown_report(title, item, transcript, visual_desc)
            _vdb_update('talent_videos', vid, status='done', report=report,
                        **_parse_teardown_sections(report))
            _vdb_update('video_jobs', job_id, video_ids=json.dumps([vid]), stage='完成')
        except Exception as e:
            err = f'{type(e).__name__}: {e}'[:300]
            _vdb_update('talent_videos', vid, status='failed', error=err)
            raise


def _run_teardown_url_job(row):
    job_id = row['job_id']
    log(f'[TeardownURL] 任务 {job_id} 开始: {row.get("url")}')
    try:
        teardown_url_pipeline(job_id, row['url'])
        _vdb_update('video_jobs', job_id, status='done', stage='完成')
        log(f'[TeardownURL] 任务 {job_id} 完成')
    except Exception as e:
        err = f'{type(e).__name__}: {e}'[:400]
        log(f'[TeardownURL] 任务 {job_id} 失败: {err}')
        _vdb_update('video_jobs', job_id, status='failed', error=err)


def collect_pipeline(collect_id, name, douyin_id):
    """执行一次完整采集，返回 dict(原始材料+截图清单)。"""
    with BROWSER.lock:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        job_shots = []
        tabs_dom = {}
        all_xhr = []

        profile, profile_name, profile_identity = _search_and_open(page, name, douyin_id, collect_id)
        _human_sleep(3, 5)
        _check_login_state(profile)
        _assert_collect_page_safe(profile)

        safe = re.sub(r'[^\w\u4e00-\u9fff]+', '_', name)[:40]
        shot = SHOTS_DIR / f'{collect_id}_{safe}_profile.png'
        try:
            profile.screenshot(path=str(shot), full_page=False)
            job_shots.append(str(shot))
        except Exception:
            pass

        bucket = []
        _attach_sniffer(profile, bucket)

        # 动态枚举实际存在的 tab（新旧两版布局都兼容），枚举失败退回固定清单
        live_tabs = _list_tabs(profile)
        tabs_to_visit = [t for t in live_tabs if t in TABS] + \
                        [t for t in live_tabs if t not in TABS]
        if not tabs_to_visit:
            tabs_to_visit = TABS
        log(f'  [Collect] 本轮 tab 清单: {tabs_to_visit}')

        for tab in tabs_to_visit:
            _ensure_alive(profile)
            _assert_collect_page_safe(profile)
            _human_sleep(1.2, 2.0)
            if not _click_tab(profile, tab):
                continue
            _human_sleep(2.2, 3.5)   # 等 tab 内容/接口加载
            _assert_collect_page_safe(profile)
            tabs_dom[tab] = _dom_snapshot(profile)
            shot = SHOTS_DIR / f'{collect_id}_{safe}_{tab}.png'
            try:
                profile.screenshot(path=str(shot))
                job_shots.append(str(shot))
            except Exception:
                pass
            # 下滚补拍一张：性别/年龄分布图、视频列表、商品表格、评价明细都在首屏之下
            try:
                profile.mouse.wheel(0, 850)
                _human_sleep(1.0, 1.8)
                shot2 = SHOTS_DIR / f'{collect_id}_{safe}_{tab}_下.png'
                profile.screenshot(path=str(shot2))
                job_shots.append(str(shot2))
                profile.mouse.wheel(0, -850)
                _human_sleep(0.5, 1.0)
            except Exception:
                pass
            # 需点开才能看到的子 tab 全部点开补拍（默认子 tab 的数据不代表全部）
            for sub in _SUB_TABS.get(tab, []):
                try:
                    profile.get_by_text(sub, exact=True).first.click(timeout=4000)
                    _human_sleep(2.2, 3.2)
                    shot3 = SHOTS_DIR / f'{collect_id}_{safe}_{tab}_{sub}.png'
                    profile.screenshot(path=str(shot3))
                    job_shots.append(str(shot3))
                    profile.mouse.wheel(0, 850)
                    _human_sleep(1.0, 1.6)
                    shot4 = SHOTS_DIR / f'{collect_id}_{safe}_{tab}_{sub}_下.png'
                    profile.screenshot(path=str(shot4))
                    job_shots.append(str(shot4))
                    profile.mouse.wheel(0, -850)
                    _human_sleep(0.5, 1.0)
                except Exception as e:
                    log(f'  [Collect] {tab}/{sub} 子tab补拍失败（非致命）: {str(e)[:80]}')
            all_xhr.append({'tab': tab, 'xhr': bucket[-XHR_MAX_PER_TAB:]})

        # ── 带货分析：先直读商品明细表格，再点开 TOP 商品明细（可点的行）──
        _ensure_alive(profile)
        top_products = []
        top_rows_direct = []
        try:
            if _click_tab(profile, '带货分析'):
                _human_sleep(2.5, 3.5)
                # ★ 2026-11-03 直读商品明细表格：新版页面点击行**不一定弹详情抽屉**
                #   （实测点击后快照整页 = 导航栏文本残渣）⇒ 先整表抓行兜底，
                #   报告端「近期带的品」直接消费这份；点击明细作为补充。
                try:
                    top_rows_direct = _extract_tab_table_rows(
                        profile, '商品', require_date=False)
                    if top_rows_direct:
                        log(f'  [Collect] 带货分析直读商品明细 {len(top_rows_direct)} 行')
                except Exception as e:
                    log(f'  [Collect] 商品明细直读失败（非致命）: {str(e)[:80]}')
                rows = profile.locator('table tbody tr')
                rn = min(rows.count(), 5)
                for i in range(rn):
                    try:
                        cell = rows.nth(i).locator('td').nth(1)
                        if cell.count() == 0:
                            continue
                        cell.click()
                        _human_sleep(1.8, 2.8)
                        detail_txt = _dom_snapshot(profile)
                        # 点击没弹抽屉时快照整页 = 导航残渣（「概览/场景分析…」且无数字），不存
                        if '概览' in detail_txt[:200] and not re.search(r'\d', detail_txt[:200]):
                            try:
                                profile.keyboard.press('Escape')
                            except Exception:
                                pass
                            continue
                        top_products.append({'row': i + 1, 'detail_text': detail_txt[:3000]})
                        try:
                            profile.keyboard.press('Escape')
                        except Exception:
                            pass
                        _human_sleep(0.8, 1.5)
                    except Exception:
                        continue
        except Exception as e:
            log(f'  [Collect] TOP商品明细点击失败（非致命）: {e}')

        # ── 视频/直播明细：滚动加载更多 + 抓表格行（报告端「近期明细」展示）──
        _ensure_alive(profile)
        details = {}
        for tab_key, out_key, marker in (('视频详情', 'video_details', '视频信息'),
                                         ('直播详情', 'live_details', '直播')):
            try:
                if _click_tab(profile, tab_key):
                    _human_sleep(2.0, 3.0)
                    rows = _extract_tab_table_rows(profile, marker)
                    for _ in range(2):
                        profile.mouse.wheel(0, 1200)
                        _human_sleep(1.0, 1.8)
                    if tab_key == '视频详情':
                        tabs_dom['视频详情_滚动后'] = _dom_snapshot(profile)
                    rows2 = _extract_tab_table_rows(profile, marker)
                    all_rows = rows + rows2
                else:
                    # 百应 2026-11 改版：视频/直播详情 tab 取消，回退「历史内容」卡。
                    # 采集流程此前在别的 tab（粉丝/带货分析…），卡只在主视图（概览）
                    # 下渲染 ⇒ 先回主视图再定位卡（2026-11-04 实测：不回概览卡不在 DOM）。
                    try:
                        _click_tab(profile, '概览')
                        _human_sleep(1.5, 2.5)
                    except Exception:
                        pass
                    if not _open_video_history(profile):
                        continue
                    if tab_key == '直播详情':
                        _human_sleep(1.0, 2.0)
                        if not _open_history_subtab(profile, '直播'):
                            continue
                    _human_sleep(2.0, 3.0)
                    all_rows = _extract_video_cards(profile)
                    if not all_rows:
                        continue
                seen, merged_rows = set(), []
                for r in all_rows:
                    key = ((r.get('cells') or [''])[0]) or r.get('title') or ''
                    if key and key not in seen:
                        seen.add(key)
                        merged_rows.append(r)
                details[out_key] = merged_rows[:12]
                log(f'  [Collect] {tab_key} 明细抓取 {len(merged_rows)} 行')
            except Exception as e:
                log(f'  [Collect] {tab_key} 明细抓取失败（非致命）: {e}')
        if top_rows_direct:
            details['product_details'] = top_rows_direct

        xhr_dump = []
        for group in all_xhr:
            keep = []
            for item in group['xhr']:
                s = json.dumps(item['body'], ensure_ascii=False)
                if len(s) > 4000:
                    s = s[:4000] + '…(截断)'
                keep.append({'url': item['url'], 'body': s})
            xhr_dump.append({'tab': group['tab'], 'xhr': keep})

        return {
            'tabs_dom': tabs_dom,
            'xhr_dump': xhr_dump,
            'top_products': top_products,
            'details': details,
            'shots': job_shots,
            'profile_url': profile.url,
            'profile_name': profile_identity.get('actual_name') or profile_name,
            'profile_douyin_id': profile_identity.get('actual_douyin_id') or '',
            'profile_identity': profile_identity,
        }


def _talent_columns():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        rows = conn.execute('PRAGMA table_info(talents)').fetchall()
        return {r[1] for r in rows}
    finally:
        conn.close()


_TALENT_COLS = None


def _normalize_fields(fields):
    """写库前规整：dict/list→JSON字符串，bool→int，None 丢弃（保留库中已有值），
    并过滤到 talents 表真实存在的列。"""
    global _TALENT_COLS
    if _TALENT_COLS is None:
        _TALENT_COLS = _talent_columns()
    out = {}
    for k, v in fields.items():
        if v is None or k not in _TALENT_COLS:
            continue
        if isinstance(v, (dict, list)):
            out[k] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, bool):
            out[k] = int(v)
        else:
            out[k] = v
    return out


def _followers_is_missing(fields) -> bool:
    """followers 缺失/哨兵零/非数字字符串 = 需要兜底链补救（公共判定）。"""
    f = (fields or {}).get('followers')
    return (f is None or (isinstance(f, (int, float)) and f <= 0)
            or (isinstance(f, str) and not f.strip().isdigit()))


def _read_followers_from_dom(tabs_dom):
    """★ fix/2026-12-06 璐妈妈案：详情页左侧面板「12.2万粉丝」确定性直读。
    事故：LLM 提取与视觉提取双双漏掉头部粉丝数，_fill_missing_fields 拿
    粉丝分析 tab 的性别百分比求和回填出 99（真值 12.2 万就在页头）。
    层级：本函数(页头确定性 regex) → 视觉概览 prompt → 性别和兜底(仍 suspect)。
    只信「数字+万+粉丝」紧邻格式或千分位纯计数；解析不到返回 None。"""
    try:
        text = '\n'.join(str(v) for v in (tabs_dom or {}).values())
        if not text.strip():
            return None
        m = re.search(r'([\d.]+)\s*万\s*粉丝', text)
        if m:
            wan = float(m.group(1))
            if 0 < wan < 100000:
                return int(wan * 10000)
        m = re.search(r'([\d,]{3,})\s*粉丝', text)
        if m:
            n = int(m.group(1).replace(',', ''))
            if 0 < n < 1000000000:
                return n
        m = re.search(r'粉丝[^\d.\u4e00-\u9fff]{0,6}([\d,]{3,})', text)
        if m:
            n = int(m.group(1).replace(',', ''))
            if 0 < n < 1000000000:
                return n
    except Exception:
        return None
    return None


def _fill_missing_fields(fields):
    """LLM 提取漏字段时兜底：
    - followers 缺失/为0 且 fan_gender 是数值字典 → 用性别分布求和回填
      （实测王悦悦呀：followers=None 但 fan_gender 合计 43110 ≈ 4.3万）
    返回 True 表示走了回填兜底 —— 说明主页粉丝数没采到（常伴随平台缓存页/坏渲染），
    调用方应打 __suspect_cache 标记，让服务端跳过派生文本刷新
    （fix/suspect-cache-guard 2026-11-03 hlb725 实锤：缓存页整组旧数据重写了 ai_analysis）。"""
    try:
        if _followers_is_missing(fields):
            fg = fields.get('fan_gender')
            if isinstance(fg, str):
                fg = json.loads(fg)
            if isinstance(fg, dict):
                total = 0
                for v in fg.values():
                    try:
                        total += int(float(v))
                    except (TypeError, ValueError):
                        pass
                if total > 0:
                    fields['followers'] = total
                    log(f'  [Collect] followers 由粉丝性别分布回填: {total}')
                    return True
    except Exception as e:
        log(f'  [Collect] followers 兜底失败（非致命）: {e}')
    return False


# ─────────────────────────────── 服务器 API ───────────────────────────────
_admin_token_cache = {'token': None, 'ts': 0}
CRED_FILE = BROWSER_DIR / 'credentials.json'


def admin_token():
    """获取（并缓存）管理员 Bearer token：自动采集数据属系统数据，写主库需要管理员身份。"""
    if _admin_token_cache['token'] and time.time() - _admin_token_cache['ts'] < 3600 * 20:
        return _admin_token_cache['token']
    creds = json.load(open(CRED_FILE, encoding='utf-8'))
    req = urllib.request.Request(
        SERVER_BASE + '/api/auth/login',
        data=json.dumps({'username': creds['username'], 'password': creds['password']}).encode('utf-8'),
        headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    tok = data.get('token')
    if not tok:
        raise RuntimeError('管理员登录失败: ' + str(data)[:200])
    _admin_token_cache['token'] = tok
    _admin_token_cache['ts'] = time.time()
    return tok


def api(method, path, body=None, timeout=30, admin=False):
    headers = {'Content-Type': 'application/json'}
    if admin:
        headers['Authorization'] = 'Bearer ' + admin_token()
    else:
        headers['X-Agent-Id'] = WORKER_AGENT_ID
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    req = urllib.request.Request(SERVER_BASE + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def db_pending():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM talent_collects WHERE status = 'pending' ORDER BY created_at ASC LIMIT 5"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ─────────────────────────────── 任务执行 ───────────────────────────────
JOBS = {}          # collect_id -> {status, stage, started, error, shots}
_job_lock = threading.Lock()
_running = threading.Event()
JOB_Q = __import__('queue').Queue()
# ★ 2026-11-09 去重登记：同一 collect_id 只许入队一次。
# 背景：/collect 控制口 INSERT 后立即 submit_collect，而 queue_loop 每 POLL_INTERVAL
# 扫一次 db_pending()——任务在队列里排队期间 DB 行仍是 'pending'，会被反复再入队。
# 浏览器线程是串行的：第一个实例正常采集到 done，后面 N 个孪生实例 claim 时
# 撞到旧状态（collecting/done）→ 服务端 409 → 孪生体把内存任务表覆盖成
# 「认领失败: HTTP Error 409: Conflict」（11-08 20:13 / 22:13 实锤，周报白fail）。
# collect_id 全局唯一（tcr_<ms>_<hex>），集合只增不减，内存代价可忽略。
_ENQUEUED = set()
_ENQUEUED_LOCK = threading.Lock()
STATE = {'browser_up': False, 'logged_in': False,
         'identity_unknown_streak': 0,
         'credits_balance': None, 'credits_low': False,
         'daren_browser_up': False, 'daren_logged_in': False,
         'captain_identity': 'unknown'}   # 浏览器线程维护，HTTP线程只读

# ★ 2026-12-12 老大指令：credits 探针（健康口加余额锚）。
# 12-12 事故链：积分 12-11 13:41 归零 → 三班 no_delivery 全挂三天，但 /health
# 照旧全绿 ——agent 没钱根本不启动浏览器，cookie 不刷新，探针才「看起来登录态掉了」。
# 因果链（老大 12-12 定性）：不是登录态掉了跑不了，是跑不了让登录态看起来掉了。
# ⇒ 余额低于阈值必须在健康口亮出来，别等三班白挂三天才人肉发现。
CREDITS_LOW_THRESHOLD = 100   # 暂定：一班 LLM 成本核出后校正（§243 待办）


def _credits_low_flag(balance):
    """余额→低水位旗标。读不到（None）不谎报低——探针宁缺不造。"""
    if balance is None:
        return False
    return balance < CREDITS_LOW_THRESHOLD


def _read_credits_balance(db_path=None):
    """读小拓 credit_accounts 余额。表不存在/读失败返回 None（不谎报）。"""
    try:
        conn = sqlite3.connect(str(db_path or DB_PATH), timeout=5)
        row = conn.execute(
            "SELECT balance FROM credit_accounts WHERE agent_id = ?",
            (SQUARE_DUTY_AGENT,)).fetchone()
        conn.close()
        return row[0] if row else None
    except Exception as e:
        log(f'[Health] credits 余额读取失败（探针留 None 不谎报）: {e}')
        return None


def _job_set(cid, **kw):
    with _job_lock:
        JOBS.setdefault(cid, {}).update(kw)


def _state_set(**kw):
    with _job_lock:
        STATE.update(kw)


def _refresh_browser_state():
    """把两个浏览器的存活/登录态写进 STATE（供 /health 读）。

    ⚠️ 2026-10-22 新增：原先只在浏览器线程**处理完一个采集 job 之后**刷新，
    而 `/open` `/open-daren` `/graceful-daren` 这些控制类 job 都在循环尾部
    刷新之前 `continue` 掉了 → 刚拉起浏览器，/health 仍显示 `daren_browser_up: false`
    → 运维误判「浏览器挂了」。现在这些分支也显式刷一次。
    """
    try:
        up, logged = BROWSER.health()
        dup, dlogged = DAREN_BROWSER.health()
        ident = BROWSER.identity() if up else 'unknown'
        # identity 连续 unknown 计数：≥3 次后 /health 显示「identity 探针未启用」
        # （老大 12-12 A1：不让人看着 bare unknown 瞎猜；身份闸数据源独立不受影响 §235）
        _streak = STATE.get('identity_unknown_streak', 0) + 1 if ident == 'unknown' else 0
        if _streak == 3:
            log('[Health] identity 连续 3 次刷新均 unknown → /health 将显示「identity 探针未启用」（显示层标注，非故障）')
        # credits 探针（老大 12-12）：随浏览器状态同一节奏刷新；
        # 跨进低水位时 WARN 留痕一次（不刷屏），恢复后同样留一条。
        _bal = _read_credits_balance()
        _low = _credits_low_flag(_bal)
        _prev_low = STATE.get('credits_low', False)
        if _low and not _prev_low:
            log(f'[Health][WARN] 小拓积分低水位：balance={_bal} < {CREDITS_LOW_THRESHOLD} '
                f'——三班即将白挂，充值唯一路径=老大（§242）；此前的「登录态掉了」误诊即此因')
        elif not _low and _prev_low and _bal is not None:
            log(f'[Health] 小拓积分低水位解除：balance={_bal}')
        _state_set(browser_up=up, logged_in=logged, captain_identity=ident,
                   daren_browser_up=dup, daren_logged_in=dlogged,
                   identity_unknown_streak=_streak,
                   credits_balance=_bal, credits_low=_low)
    except Exception:
        pass


def submit_collect(row):
    """任意线程调用：把任务放入队列，由唯一浏览器线程执行。

    ★ 同一 collect_id 幂等：已登记过的直接跳过（防 queue_loop 与 /collect
    双入口重复入队，孪生实例 claim 409 覆盖任务状态——见 _ENQUEUED 注释）。
    注意：BrowserLoopPoisoned 自愈路径（浏览器线程内 JOB_Q.put 重新入队）
    不走本函数，不受影响。
    """
    cid = row.get('id') if isinstance(row, dict) else None
    if cid:
        with _ENQUEUED_LOCK:
            if cid in _ENQUEUED:
                log(f'[Queue] {cid} 已在队列/执行中，跳过重复入队')
                return
            _ENQUEUED.add(cid)
    JOB_Q.put(row)


class BrowserLoopPoisoned(Exception):
    """浏览器线程的 asyncio 事件循环被污染（Chromium 崩溃后遗症），
    本线程已无法再用 sync_playwright，必须换新线程。"""


def _reset_browser_instances():
    """丢弃被污染的 Browser 实例状态（旧线程里的残留 loop 随线程消亡）。"""
    for b in (BROWSER, DAREN_BROWSER):
        try:
            b.ctx = None
            b.page = None
            b._pw = None
        except Exception:
            pass


_browser_thread = None


def _ensure_browser_thread():
    """浏览器工作线程托管：挂了或中毒退出后由下一个任务触发重建。"""
    global _browser_thread
    if _browser_thread is None or not _browser_thread.is_alive():
        _browser_thread = threading.Thread(target=_browser_loop, daemon=True)
        _browser_thread.start()
        log('[BrowserLoop] 工作线程已启动')


def _switch_to(browser, other):
    """要开 browser，先把另一个关掉。

    ⚠️ 2026-10-21：Playwright **sync API 一个线程只能有一个实例**。
      团长端（buyin.jinritemai.com，采集达人数据）和达人端（抖店达人工作台，
      查商品数据）是两套独立 profile，但共用同一条浏览器工作线程 →
      第二个一起就报「Sync API inside the asyncio loop」。
      策略：**职责分离 + 互斥切换** —— 开一个先关另一个。
      关浏览器不丢登录态（cookie 在 profile 目录里，关闭时才落盘）。
    """
    try:
        if other.up():
            log(f'[BrowserLoop] 切换浏览器：先关闭 {other.label}'
                f'（{other.profile_dir.name}）')
            other.close()
    except Exception as e:
        log(f'[BrowserLoop] 关闭 {other.label} 失败（继续尝试开启）: {e}')
    return browser.ensure()


def _browser_loop():
    """Playwright  sync API 要求对象只在创建它的线程使用——
    所有浏览器操作集中在这一条线程。"""
    log('[BrowserLoop] 浏览器工作线程启动')
    _queue_mod = __import__('queue')
    while True:
        try:
            # 空闲超时 = 周期性 STATE 刷新窗口（P2-⑥ 前置：/health 登录态
            # 只在 job 后刷新，job 之间是陈旧值——11-18 团长端扫码重登时
            # 15 分钟轮询全程读到陈旧的 logged_in=false，扫码与否根本分不清。
            # 每 60s 空闲刷新一次，watch/preflight/重登轮询的才是真信号）
            row = JOB_Q.get(timeout=60)
        except _queue_mod.Empty:
            _refresh_browser_state()
            continue
        if row is None:
            break
        if row.get('_open_browser'):
            try:
                page = _switch_to(BROWSER, DAREN_BROWSER)
                page.goto(BUYIN_HOME, timeout=60000)
                log('[Control] 已打开百应首页（如需登录请扫码）')
                _refresh_browser_state()   # ★ 2026-10-22：控制类 job 也要刷状态
            except Exception as e:
                log(f'[Control] 打开浏览器失败: {e}')
            continue
        if row.get('_open_daren_browser'):
            try:
                page = _switch_to(DAREN_BROWSER, BROWSER)
                page.goto(DAREN_HOME, timeout=60000)
                page.wait_for_load_state('domcontentloaded')
                _human_sleep(3, 5)
                # 未登录时：官网右上角「登录」→ 选「达人工作台」
                if 'login' in page.url or DAREN_BROWSER.health()[1] is False:
                    try:
                        page.locator('text=登录').first.click(timeout=8000)
                        _human_sleep(1.5, 2.5)
                        page.locator('text=达人工作台').first.click(timeout=8000)
                        _human_sleep(3, 5)
                    except Exception as e:
                        log(f'[Control] 官网登录入口点击失败（可人工操作）: {e}')
                log(f'[Control] 达人端入口已打开 url={page.url}')
                # ★ 2026-10-22 立刻刷新状态：否则 /health 一直显示 daren_browser_up=false
                #   （这些控制类 job 都在循环尾部的状态刷新**之前** continue 掉了）。
                #   症状：刚 open-daren 拉起浏览器，health 却说没起来 → 误判「浏览器挂了」。
                _refresh_browser_state()
            except Exception as e:
                log(f'[Control] 打开达人端浏览器失败: {e}')
            continue
        if row.get('_graceful_daren'):
            try:
                DAREN_BROWSER.close()
                log('[Control] 达人端浏览器已优雅关闭（cookie 已落盘）')
            except Exception as e:
                log(f'[Control] 优雅关闭失败: {e}')
            continue
        if row.get('_probe_product_api'):
            # 探测达人端「按商品ID 查商品」的真实接口。
            # 目的：商品链接的页面正文里没有商品数据（实测留存 HTML 389KB，
            #      product_id 出现 0 次），必须用商品ID 走接口拿结构化数据。
            # 做法：进达人工作台 → 拦截 XHR → 打印接口路径 + 响应片段。
            pid = str(row.get('product_id') or '').strip()
            try:
                page = _switch_to(DAREN_BROWSER, BROWSER)
                hits = []

                def _on_resp(r):
                    try:
                        u = r.url
                        if '/api' in u or 'product' in u.lower() or 'commodity' in u.lower():
                            hits.append((r.status, u[:220]))
                    except Exception:
                        pass
                page.on('response', _on_resp)
                target = (row.get('url') or '').strip()
                if not target:
                    target = DAREN_HOME
                page.goto(target, timeout=60000)
                page.wait_for_load_state('domcontentloaded')
                _human_sleep(4, 6)
                # 官网 → 进达人工作台。
                # ⚠️ 不用文本点击：顶部导航是 hover 下拉，click 会被弹窗
                #    （div.styles_box__rPJpd）拦截 pointer events。
                #    直接把导航里所有 href 抓出来，挑出工作台入口自己跳。
                if 'douyinec.com' in page.url:
                    try:
                        hrefs = page.evaluate(
                            "() => Array.from(document.querySelectorAll('a'))"
                            ".map(a => (a.textContent||'').trim() + '|' + (a.getAttribute('href')||''))"
                            ".filter(x => x.includes('|') && x.split('|')[1])")
                        cands = [h for h in hrefs
                                 if any(k in h for k in ('达人工作台', 'daren', 'buyin', 'workbench'))]
                        log(f'[Control] 官网导航候选 {len(cands)} 条: {cands[:12]}')
                        pick = None
                        for h in cands:
                            txt, href = h.split('|', 1)
                            if '达人工作台' in txt and '机构' not in txt:
                                pick = href
                                break
                        if not pick:
                            for h in cands:
                                txt, href = h.split('|', 1)
                                if 'daren' in href.lower():
                                    pick = href
                                    break
                        if pick:
                            if pick.startswith('//'):
                                pick = 'https:' + pick
                            elif pick.startswith('/'):
                                pick = 'https://www.douyinec.com' + pick
                            page.goto(pick, timeout=60000)
                            page.wait_for_load_state('domcontentloaded')
                            _human_sleep(5, 8)
                            log(f'[Control] 跳转达人工作台 → url={page.url}')
                    except Exception as e:
                        log(f'[Control] 官网入口跳转失败: {e}')
                # 若停在角色选择页 → 进达人工作台
                if 'roles-select' in page.url:
                    try:
                        page.get_by_text('登录达人工作台', exact=True).first.click(timeout=8000)
                        page.wait_for_load_state('domcontentloaded')
                        _human_sleep(4, 6)
                    except Exception as e:
                        log(f'[Control] 进达人工作台失败: {e}')
                # 可选：在页面上点某个导航文本（如「选品」）；click_seq 逗号分隔多步
                click_seq = [t for t in str(row.get('click_seq') or '').split(',') if t.strip()]
                if click_seq:
                    for step in click_seq:
                        try:
                            loc = page.locator(f'text={step}').first
                            loc.click(timeout=10000)
                            page.wait_for_load_state('domcontentloaded')
                            _human_sleep(5, 8)
                            log(f'[Control] 已点「{step}」→ url={page.url}')
                        except Exception as e:
                            log(f'[Control] 点「{step}」失败: {e}')
                click_text = str(row.get('click_text') or '').strip()
                if click_text:
                    try:
                        loc = page.locator(f'text={click_text}').first
                        loc.click(timeout=10000)
                        page.wait_for_load_state('domcontentloaded')
                        _human_sleep(5, 8)
                        log(f'[Control] 已点「{click_text}」→ url={page.url}')
                    except Exception as e:
                        log(f'[Control] 点「{click_text}」失败: {e}')
                # 可选：在搜索框输入商品ID并回车（找「按ID查商品」的接口）
                search_text = str(row.get('search_text') or '').strip()
                if search_text:
                    try:
                        inputs = page.locator('input[type=text], input:not([type])')
                        n = inputs.count()
                        log(f'[Control] 页面文本框 {n} 个')
                        done = False
                        for i in range(min(n, 6)):
                            try:
                                el = inputs.nth(i)
                                ph = (el.get_attribute('placeholder') or '')
                                el.click(timeout=3000)
                                el.fill(search_text)
                                el.press('Enter')
                                done = True
                                log(f'[Control] 已在输入框#{i}（placeholder={ph!r}）'
                                    f'填入 {search_text} 并回车')
                                break
                            except Exception as e:
                                log(f'[Control] 输入框#{i} 失败: {e}')
                        if not done:
                            log('[Control] 没找到可用输入框')
                        page.wait_for_load_state('domcontentloaded')
                        _human_sleep(6, 10)
                    except Exception as e:
                        log(f'[Control] 搜索失败: {e}')
                # 抓页面里所有链接路径（定位「选品广场」等子页 URL 用）
                try:
                    hrefs = page.evaluate(
                        "() => Array.from(document.querySelectorAll('a'))"
                        ".map(a => (a.textContent||'').trim() + '|' + (a.getAttribute('href')||''))"
                        ".filter(x => x.includes('|') && x.split('|')[1])")
                    with _job_lock:
                        STATE.setdefault('daren_api_probe', {})['hrefs'] = hrefs[:120]
                except Exception as e:
                    log(f'[Control] href 抓取失败: {e}')
                # 抓页面里能直接读到的菜单结构（里面有各功能页的真实路径）
                try:
                    menu = page.evaluate("""async () => {
                        try {
                            const r = await fetch('/api/permission/menu', {credentials:'include'});
                            const t = await r.text();
                            return t.slice(0, 4000);
                        } catch (e) { return 'ERR ' + e; }
                    }""")
                    with _job_lock:
                        STATE.setdefault('daren_api_probe', {})['menu'] = menu
                except Exception as e:
                    log(f'[Control] 菜单抓取失败: {e}')
                body = ''
                try:
                    body = page.evaluate(
                        "() => (document.body ? document.body.innerText : '').slice(0, 600)")
                except Exception:
                    pass
                with _job_lock:
                    STATE['daren_api_probe'] = {
                        'url': page.url, 'title': page.title()[:80],
                        'body': body, 'hits': hits[:60], 'product_id': pid,
                        'net': list(DAREN_BROWSER.net_log[-80:])}
                log(f'[Control] 商品API探测 url={page.url} hits={len(hits)}')
                for st, u in hits[:25]:
                    log(f'    XHR {st} {u}')
                log(f'[Control] body: {body[:300]!r}')
            except Exception as e:
                log(f'[Control] 商品API探测失败: {e}')
            continue
        if row.get('_captain_shot'):
            # 团长端当前页截图 + 正文（不切换浏览器——与 _daren_shot 的关键区别，
            # 登录引导期间不能把被引导端切走）
            try:
                if not BROWSER.up():
                    raise RuntimeError('团长端浏览器未启动')
                page = BROWSER.page
                safe = re.sub(r'[^\w]+', '_', str(row.get('name') or 'captain'))[:40]
                path = SHOTS_DIR / f'captain_{safe}_{int(time.time())}.png'
                page.screenshot(path=str(path))
                txt = ''
                try:
                    txt = page.evaluate(
                        "() => (document.body ? document.body.innerText : '').slice(0, 900)")
                except Exception:
                    pass
                with _job_lock:
                    STATE['captain_shot'] = {'path': str(path), 'url': page.url,
                                             'title': page.title()[:80], 'body': txt}
                log(f'[Control] 团长端截图已存: {path.name}')
            except Exception as e:
                log(f'[Control] 团长端截图失败: {e}')
            continue
        if row.get('_daren_shot'):
            # 达人端当前页截图 + 正文（判断停在哪个页面/是否扫码页用）
            try:
                page = _switch_to(DAREN_BROWSER, BROWSER)
                safe = re.sub(r'[^\w]+', '_', str(row.get('name') or 'daren'))[:40]
                path = SHOTS_DIR / f'daren_{safe}_{int(time.time())}.png'
                page.screenshot(path=str(path))
                txt = ''
                try:
                    txt = page.evaluate(
                        "() => (document.body ? document.body.innerText : '').slice(0, 900)")
                except Exception:
                    pass
                with _job_lock:
                    STATE['daren_shot'] = {'path': str(path), 'url': page.url,
                                          'title': page.title()[:80], 'body': txt}
                log(f'[Control] 达人端截图已存: {path.name}')
            except Exception as e:
                with _job_lock:
                    STATE['daren_shot'] = {'error': str(e)}
                log(f'[Control] 达人端截图失败: {e}')
            continue
        if row.get('_captain_click'):
            # 团长端按文字点击（镜像 _daren_click，关键区别：不切换浏览器——
            # 登录引导期间不能把被引导端切走）
            ctext = str(row.get('text') or '').strip()
            cnth = int(row.get('nth') or 0)
            cwait = float(row.get('wait') or 4.0)
            curl_ = str(row.get('url') or '').strip()
            out = {'text': ctext, 'nth': cnth, 'ok': False}
            try:
                if not BROWSER.up() or BROWSER.page.is_closed():
                    raise RuntimeError('团长端浏览器未启动')
                page = BROWSER.page
                if curl_:
                    # 先导航（登录引导主路径）：未登录访问 /dashboard 业务路径，
                    # 平台会弹到 passport 登录墙（§110 实证），墙上有扫码二维码
                    page.goto(curl_, timeout=60000)
                    page.wait_for_load_state('domcontentloaded')
                    _human_sleep(3, 5)
                out['start_url'] = page.url
                if row.get('dump_links'):
                    # 只读：倒出页面上的链接（text+href），找登录入口用——
                    # 不猜 URL，问页面自己（官网登录入口改版后靠肉眼找不靠谱）
                    try:
                        links = page.evaluate(
                            "() => Array.from(document.querySelectorAll('a'))"
                            ".map(a => [a.innerText || '', a.href || ''])"
                            ".filter(x => x[1])")
                        keys = ('jinritemai', 'buyin', 'login', 'passport',
                                'sso', 'douyinec')
                        out['links'] = [x for x in links
                                        if any(k in x[1].lower() for k in keys)]
                        out['all_link_count'] = len(links)
                        # 二维码/扫码触发元素候选（img alt/class、含 qr/scan 的节点）
                        out['imgs'] = page.evaluate(
                            "() => Array.from(document.querySelectorAll("
                            "'img, [class*=qr], [class*=scan], [class*=Qr], "
                            "[class*=Scan], [class*=code]'))"
                            ".map(e => [e.tagName, e.alt || '', "
                            "(e.className||'').toString().slice(0,60), "
                            "(e.src||'').slice(-60)])")
                        out['ok'] = True
                    except Exception as e:
                        out['error'] = f'倒链接失败: {e}'
                    with _job_lock:
                        STATE['captain_click'] = out
                    log(f"[Control] 团长端倒链接: {len(out.get('links') or [])} 条命中")
                    continue
                csel = str(row.get('selector') or '').strip()
                cx = row.get('x')
                cy = row.get('y')
                if cx is not None and cy is not None:
                    # 坐标直点（图标类无语义元素的最后手段）：CSS 像素，viewport 原点
                    try:
                        page.mouse.click(float(cx), float(cy), delay=80)
                        _human_sleep(cwait, cwait + 2.0)
                        shot = SHOTS_DIR / f'captainclick_{int(time.time())}.png'
                        page.screenshot(path=str(shot))
                        out.update({'ok': True, 'shot': str(shot), 'url': page.url,
                                    'matched': 1, 'by': 'xy'})
                        try:
                            out['body'] = page.evaluate(
                                "() => (document.body ? document.body.innerText : '').slice(0, 2000)")
                        except Exception:
                            out['body'] = ''
                    except Exception as e:
                        out['error'] = f'坐标点击失败: {e}'
                    with _job_lock:
                        STATE['captain_click'] = out
                    log(f"[Control] 团长端坐标点击 ({cx},{cy}): ok={out['ok']}")
                    continue
                if csel:
                    # CSS 直点（登录图标/二维码切换按钮这类无语义文字的元素）
                    try:
                        sel_loc = page.locator(csel)
                        out['matched'] = sel_loc.count()
                        if out['matched']:
                            sel_loc.nth(min(int(row.get('sel_nth') or 0),
                                            out['matched'] - 1)).click(timeout=12000)
                            _human_sleep(cwait, cwait + 2.0)
                            shot = SHOTS_DIR / f'captainclick_{int(time.time())}.png'
                            page.screenshot(path=str(shot))
                            out['shot'] = str(shot)
                            out['ok'] = True
                            out['url'] = page.url
                            try:
                                out['body'] = page.evaluate(
                                    "() => (document.body ? document.body.innerText : '').slice(0, 2000)")
                            except Exception:
                                out['body'] = ''
                        else:
                            out['error'] = f'selector 无命中: {csel}'
                    except Exception as e:
                        out['error'] = f'selector 点击失败: {e}'
                    with _job_lock:
                        STATE['captain_click'] = out
                    log(f"[Control] 团长端 selector 点击: ok={out['ok']}")
                    continue
                loc = page.get_by_text(ctext, exact=False)
                cnt = loc.count()
                out['matched'] = cnt
                if cnt == 0:
                    if curl_ and buyin_auth.is_login_url(page.url):
                        # 没找到文字但已落在登录墙 = 引导成功（扫码页就位）
                        out['ok'] = True
                        out['note'] = '已落在登录墙（passport），扫码页就位'
                        shot = SHOTS_DIR / f'captainclick_{int(time.time())}.png'
                        page.screenshot(path=str(shot))
                        out['shot'] = str(shot)
                        out['url'] = page.url
                    else:
                        out['error'] = f'页面上找不到文字「{ctext}」'
                        # 失败也留现场：截图+URL+正文（登录引导排障全靠它）
                        try:
                            shot = SHOTS_DIR / f'captainclick_{int(time.time())}.png'
                            page.screenshot(path=str(shot))
                            out['shot'] = str(shot)
                            out['url'] = page.url
                            out['body'] = page.evaluate(
                                "() => (document.body ? document.body.innerText : '').slice(0, 1500)")
                        except Exception:
                            pass
                else:
                    idx = min(cnth, cnt - 1)
                    out['clicked'] = idx
                    loc.nth(idx).click(timeout=12000)
                    _human_sleep(cwait, cwait + 2.0)
                    # 菜单项常 target=_blank 开新标签——取最新标签为落点
                    tabs = BROWSER.ctx.pages
                    out['tabs'] = len(tabs)
                    target = tabs[-1] if len(tabs) > 1 else page
                    if target is not page and not target.is_closed():
                        try:
                            target.bring_to_front()
                        except Exception:
                            pass
                        page = target
                        BROWSER.page = target   # 跟踪活跃标签，probe/health 不盯死旧页
                        with _job_lock:
                            STATE['browser_tabs'] = len(tabs)
                    shot = SHOTS_DIR / f'captainclick_{int(time.time())}.png'
                    page.screenshot(path=str(shot))
                    out['shot'] = str(shot)
                    out['ok'] = True
                    out['url'] = page.url
                    try:
                        out['body'] = page.evaluate(
                            "() => (document.body ? document.body.innerText : '').slice(0, 2000)")
                    except Exception:
                        out['body'] = ''
                with _job_lock:
                    STATE['captain_click'] = out
                log(f"[Control] 团长端点击「{ctext}」: ok={out['ok']} matched={cnt}")
            except Exception as e:
                with _job_lock:
                    STATE['captain_click'] = {'text': ctext, 'ok': False,
                                              'error': str(e)}
                log(f'[Control] 团长端点击失败: {e}')
            continue
        if row.get('_daren_click'):
            # ★ 达人端「按文字点元素 + 抓它触发的接口」（2026-10-24）
            #   用途：平台 UI 里的真数据入口（如「选品车」）靠猜路径不靠谱，
            #   直接点一下看它调什么接口，拿到**平台自己的契约**。
            #   body: {text: 元素文字, nth: 第几个(默认0), tag: 标签, wait: 等待秒}
            ctext = str(row.get('text') or '').strip()
            cnth = int(row.get('nth') or 0)
            ctag = re.sub(r'[^\w]+', '_', str(row.get('tag') or 'click'))[:40]
            cwait = float(row.get('wait') or 4.0)
            curl_ = str(row.get('url') or '').strip()
            out = {'text': ctext, 'nth': cnth, 'ok': False}
            try:
                page = _switch_to(DAREN_BROWSER, BROWSER)
                # 先导航到目标页（否则新开的浏览器停在空白页，点不到任何东西）
                if curl_:
                    page.goto(curl_, timeout=45000)
                    page.wait_for_load_state('domcontentloaded')
                    _human_sleep(3, 5)
                out['start_url'] = page.url
                with _job_lock:
                    DAREN_BROWSER.net_log.clear()
                loc = page.get_by_text(ctext, exact=False)
                cnt = loc.count()
                out['matched'] = cnt
                if cnt == 0:
                    out['error'] = f'页面上找不到文字「{ctext}」'
                else:
                    idx = min(cnth, cnt - 1)
                    out['clicked'] = idx
                    loc.nth(idx).click(timeout=12000)
                    _human_sleep(cwait, cwait + 2.0)
                    shot = SHOTS_DIR / f'darenclick_{ctag}_{int(time.time())}.png'
                    page.screenshot(path=str(shot))
                    out['shot'] = str(shot)
                    out['url'] = page.url
                    try:
                        out['body'] = page.evaluate(
                            "() => (document.body ? document.body.innerText : '').slice(0, 2000)")
                    except Exception:
                        out['body'] = ''
                    with _job_lock:
                        out['net'] = [dict(r) for r in DAREN_BROWSER.net_log[-30:]]
                    out['ok'] = True
                    log(f'[Control] 达人端点击「{ctext}」完成 url={out["url"]} '
                        f'接口数={len(out["net"])}')
            except Exception as e:
                out['error'] = str(e)[:200]
                log(f'[Control] 达人端点击「{ctext}」失败: {e}')
            with _job_lock:
                STATE['daren_click'] = out
            continue
        if row.get('_daren_search'):
            # ★★ 达人端「按商品ID 能不能搜到商品」实证（2026-10-24 老大要的）
            #   真·页面操作：在**达人端页面的搜索框**里输入商品ID → 回车 → 截图。
            #   ⚠️ 为什么必须页面实证（不能用接口结论代替）：
            #      我们的链路前提是「达人把商品ID发给我们，我们能查到对应商品」。
            #      如果平台搜索框**只认关键词不认ID**，整条链路的前提就是错的，
            #      而接口层 `search_text=ID` 能返回数据**不代表页面能搜到**。
            #   产出：① 搜索前后截图 ② 结果页正文 ③ 本次搜索触发的接口
            #      （含请求体，用来证明平台是不是真拿 ID 去查的）
            pid = str(row.get('pid') or '').strip()
            tag = re.sub(r'[^\w]+', '_', str(row.get('tag') or 'pid'))[:40]
            target_url = str(row.get('url') or '').strip()
            out = {'pid': pid, 'ok': False}
            try:
                page = _switch_to(DAREN_BROWSER, BROWSER)
                # ① 回到达人端工作台（全局搜索框在那儿）
                if 'douyinec' not in (page.url or ''):
                    page.goto(DAREN_HOME, timeout=60000)
                    page.wait_for_load_state('domcontentloaded')
                    _human_sleep(3, 5)
                out['start_url'] = page.url
                # ①-b 可指定目标页（直达不行就退回点导航）
                #     支持一次给多个候选 URL，逐个试，谁有搜索框就用谁
                cand_urls = row.get('urls') or ([target_url] if target_url else [])
                tried = []
                for cu in cand_urls:
                    cu = str(cu or '').strip()
                    if not cu:
                        continue
                    rec = {'url': cu}
                    try:
                        page.goto(cu, timeout=45000)
                        page.wait_for_load_state('domcontentloaded')
                        _human_sleep(3, 5)
                        rec['final'] = page.url
                        rec['title'] = page.title()[:80]
                        try:
                            rec['inputs'] = page.evaluate("""() => {
                                const rs = [];
                                document.querySelectorAll('input, textarea').forEach(el => {
                                    const r = el.getBoundingClientRect();
                                    rs.push({ph: el.placeholder || '', type: el.type || '',
                                             vis: r.width > 0 && r.height > 0});
                                });
                                return rs;
                            }""")
                        except Exception:
                            rec['inputs'] = []
                        vis = [i for i in (rec.get('inputs') or []) if i.get('vis')]
                        rec['visible_inputs'] = len(vis)
                        if vis:
                            rec['hit'] = True
                    except Exception as e:
                        rec['error'] = str(e)[:140]
                    tried.append(rec)
                    if rec.get('hit'):
                        break
                out['tried'] = tried
                out['goto_url'] = page.url
                out['goto_title'] = page.title()[:80]
                # ② 先把页面上所有可见输入框 + 导航链接摸出来（认 placeholder，别猜）
                try:
                    out['inputs'] = page.evaluate("""() => {
                        const rs = [];
                        document.querySelectorAll('input, textarea').forEach(el => {
                            const r = el.getBoundingClientRect();
                            rs.push({
                                tag: el.tagName, type: el.type || '',
                                ph: el.placeholder || '',
                                val: el.value || '',
                                visible: r.width > 0 && r.height > 0
                            });
                        });
                        return rs;
                    }""")
                except Exception as e:
                    out['inputs_error'] = str(e)[:120]
                try:
                    out['links'] = page.evaluate("""() => {
                        const seen = new Set(); const rs = [];
                        document.querySelectorAll('a, [role=menuitem], [class*=menu] *').forEach(el => {
                            const t = (el.innerText || '').trim();
                            if (!t || t.length > 18) return;
                            const k = t + '|' + (el.getAttribute('href') || '');
                            if (seen.has(k)) return;
                            seen.add(k);
                            const r = el.getBoundingClientRect();
                            rs.push({t: t, href: (el.getAttribute('href') || '').slice(0, 90),
                                     vis: r.width > 0 && r.height > 0});
                        });
                        return rs.slice(0, 60);
                    }""")
                except Exception as e:
                    out['links_error'] = str(e)[:120]
                # ③ 清空网络日志：证明「这次搜索到底调了哪个接口」
                with _job_lock:
                    DAREN_BROWSER.net_log.clear()
                # ④ 找搜索框（优先 placeholder 含「搜索/商品/搜」）
                box = None
                try:
                    cands = page.locator('input[type="text"], input:not([type])')
                    n = min(cands.count(), 12)
                    scored = []
                    for i in range(n):
                        c = cands.nth(i)
                        try:
                            if not c.is_visible():
                                continue
                            ph = (c.get_attribute('placeholder') or '')
                            rank = 0 if any(k in ph for k in ('搜索', '商品', '搜')) else 1
                            scored.append((rank, i, c, ph))
                        except Exception:
                            continue
                    if scored:
                        scored.sort(key=lambda t: (t[0], t[1]))
                        box = scored[0][2]
                        out['placeholder'] = scored[0][3][:60]
                except Exception as e:
                    out['box_error'] = str(e)[:120]
                if box is None:
                    out['error'] = '页面上没找到可用的输入框'
                    log(f'[Control] 达人端搜索失败({pid}): {out["error"]}')
                else:
                    try:
                        box.click(timeout=10000)
                        _human_sleep(0.4, 0.9)
                        box.fill(pid)
                        _human_sleep(0.8, 1.5)
                        shot_in = SHOTS_DIR / f'darensearch_{tag}_输入.png'
                        page.screenshot(path=str(shot_in))
                        out['shot_input'] = str(shot_in)
                        box.press('Enter')
                        _human_sleep(4.0, 6.5)
                        # 结果页截图：首屏 + 整页
                        shot1 = SHOTS_DIR / f'darensearch_{tag}_结果.png'
                        page.screenshot(path=str(shot1))
                        out['shot_result'] = str(shot1)
                        try:
                            shot2 = SHOTS_DIR / f'darensearch_{tag}_结果_整页.png'
                            page.screenshot(path=str(shot2), full_page=True)
                            out['shot_full'] = str(shot2)
                        except Exception:
                            pass
                        out['result_url'] = page.url
                        out['title'] = page.title()[:80]
                        try:
                            out['body'] = page.evaluate(
                                "() => (document.body ? document.body.innerText : '').slice(0, 2500)")
                        except Exception:
                            out['body'] = ''
                        # 本次搜索触发的接口（证明平台怎么查的）
                        with _job_lock:
                            out['net'] = [dict(r) for r in DAREN_BROWSER.net_log[-25:]]
                        out['ok'] = True
                        log(f'[Control] 达人端搜索完成 pid={pid} url={out["result_url"]} '
                            f'接口数={len(out["net"])}')
                    except Exception as e:
                        out['error'] = str(e)[:200]
                        log(f'[Control] 达人端搜索异常({pid}): {e}')
            except Exception as e:
                out['error'] = str(e)[:200]
                log(f'[Control] 达人端搜索失败({pid}): {e}')
            with _job_lock:
                STATE['daren_search'] = out
            continue
        if row.get('_daren_fetch'):
            # 在达人端页面上下文里 fetch 任意接口（自带登录 cookie）。
            # 用途：抓到接口路径后直接调用取结构化数据；也用于盲探候选路径。
            path = str(row.get('path') or '').strip()
            method = str(row.get('method') or 'GET').upper()
            body = row.get('body')
            # ★ tag：让并发/连续的多次 fetch 各自留结果，不再互相覆盖
            #   （2026-10-24 踩过：连发 identity+cart 两次，取到的都是第一次的结果）
            ftag = str(row.get('tag') or '').strip()
            try:
                page = _switch_to(DAREN_BROWSER, BROWSER)
                # ★ 必须在 buyin 域内才能 fetch（跨域 CORS 拦；about:blank 没有 base URL）
                try:
                    _ensure_buyin_page(page)
                except Exception as e:
                    log(f'[Control] 达人端落域失败（仍尝试绝对 URL）: {e}')
                full = path if path.startswith('http') else (
                    'https://buyin.jinritemai.com' + path)
                out = page.evaluate("""async (args) => {
                    try {
                        const opt = {method: args.method, credentials: 'include'};
                        if (args.body) {
                            opt.headers = {'Content-Type': 'application/json'};
                            opt.body = typeof args.body === 'string'
                                       ? args.body : JSON.stringify(args.body);
                        }
                        const r = await fetch(args.path, opt);
                        const t = await r.text();
                        // 2MB：榜单接口(board_pmt) count=100 单页 ≈ 440KB，
                        // 400KB 会把响应腰斩成非法 JSON（code=None）
                        return {status: r.status, text: t.slice(0, 2000000)};
                    } catch (e) { return {error: String(e)}; }
                }""", {'path': full, 'method': method, 'body': body})
                rec = {'path': full, 'method': method,
                       'at': time.strftime('%H:%M:%S'), 'out': out}
                with _job_lock:
                    STATE['daren_fetch'] = rec
                    if ftag:
                        STATE.setdefault('daren_fetch_tags', {})[ftag] = rec
                log(f'[Control] 达人端 fetch {method} {full} → {str(out)[:200]}')
            except Exception as e:
                rec = {'path': path, 'error': str(e)}
                with _job_lock:
                    STATE['daren_fetch'] = rec
                    if ftag:
                        STATE.setdefault('daren_fetch_tags', {})[ftag] = rec
                log(f'[Control] 达人端 fetch 失败: {e}')
            continue
        if row.get('_identity_check'):
            # 只读身份核对：搜索→主页→平台身份响应；不逐 tab、不 LLM、不写达人库。
            check_id = str(row.get('douyin_id') or '').strip()
            check_name = str(row.get('name') or '').strip()
            out = {'ok': False, 'status': 'running', 'requested_name': check_name,
                   'requested_douyin_id': check_id, 'business_writes': 0,
                   'llm_calls': 0, 'detail_tabs_visited': 0}
            with _job_lock:
                STATE.setdefault('identity_checks', {})[check_id] = out
            try:
                page = _switch_to(BROWSER, DAREN_BROWSER)
                profile, picked_name, identity = _search_and_open(
                    page, check_name, check_id, f'identity_{check_id}')
                out = {**out, 'ok': True, 'status': identity.get('status'),
                       'picked_name': picked_name, 'profile_url': profile.url,
                       'actual_name': identity.get('actual_name'),
                       'actual_douyin_id': identity.get('actual_douyin_id'),
                       'id_source': identity.get('id_source'),
                       'evidence_urls': identity.get('evidence_urls') or []}
                try:
                    out['profile_head'] = profile.evaluate(
                        "() => (document.body.innerText || '').slice(0, 1800)")
                except Exception:
                    out['profile_head'] = ''
            except Exception as exc:
                out = {**out, 'status': 'unverified', 'error': f'{type(exc).__name__}: {exc}'}
            with _job_lock:
                STATE.setdefault('identity_checks', {})[check_id] = out
            log(f'[IdentityCheck] {check_id} ok={out["ok"]} '
                f'actual={out.get("actual_name")!r}/{out.get("actual_douyin_id")!r} '
                f'error={out.get("error")!r}')
            continue
        if row.get('_probe_daren'):
            try:
                info = {'up': DAREN_BROWSER.up(), 'url': None, 'cookies': []}
                if DAREN_BROWSER.up() and DAREN_BROWSER.page and not DAREN_BROWSER.page.is_closed():
                    info['url'] = DAREN_BROWSER.page.url
                    cs = DAREN_BROWSER.ctx.cookies()
                    info['cookies'] = sorted({f"{c.get('domain','')}:{c.get('name')}" for c in cs})
                    # performance API：抓当前页所有资源请求 URL（含无响应的），
                    # 补充 context 监听器可能漏掉的（如页面加载早期）
                    try:
                        res = DAREN_BROWSER.page.evaluate(
                            "() => performance.getEntriesByType('resource')"
                            ".map(r => r.name).filter(u => u.includes('/api') || u.includes('jinritemai'))"
                            ".slice(-80)")
                        info['resources'] = res
                    except Exception as e:
                        info['resources'] = [f'ERR {e}']
                with _job_lock:
                    STATE['daren_probe'] = info
                    STATE['daren_net_count'] = len(DAREN_BROWSER.net_log)
                log(f"[Control] probe: url={info['url']} cookies={len(info['cookies'])}")
            except Exception as e:
                log(f'[Control] probe 失败: {e}')
        if row.get('_probe_captain'):
            # 团长端镜像 probe（P2-⑥ 前置）：只读——当前 URL + cookie 名，
            # 不导航不点击。重登诊断「扫码页到底在不在/扫了没有」全靠它。
            try:
                info = {'up': BROWSER.up(), 'url': None, 'cookies': []}
                if BROWSER.up() and BROWSER.page and not BROWSER.page.is_closed():
                    info['url'] = BROWSER.page.url
                    cs = BROWSER.ctx.cookies()
                    info['cookies'] = sorted(
                        {f"{c.get('domain','')}:{c.get('name')}" for c in cs})
                with _job_lock:
                    STATE['captain_probe'] = info
                log(f"[Control] captain probe: url={info['url']} "
                    f"cookies={len(info['cookies'])}")
            except Exception as e:
                log(f'[Control] captain probe 失败: {e}')
            continue
        try:
            # 顺手刷新登录态标记（供 /health 读取）
            try:
                up, logged = BROWSER.health()
                dup, dlogged = DAREN_BROWSER.health()
                _state_set(browser_up=up, logged_in=logged,
                           daren_browser_up=dup, daren_logged_in=dlogged)
            except Exception:
                pass
            if row.get('_teardown_url'):
                _run_teardown_url_job(row)
            elif row.get('_teardown'):
                _run_teardown_job(row)
            elif row.get('_product'):
                _run_product_impl(row)
            elif row.get('_product_url'):
                _run_product_url_impl(row)
            elif row.get('_daren_product'):
                _run_daren_product_impl(row)
            elif row.get('_daren_api'):
                _run_daren_api_impl(row)
            elif row.get('_square_scan'):
                _run_square_scan_impl(row)
            elif row.get('_square_contact'):
                _run_square_contact_impl(row)
            elif row.get('_square_lookup'):
                _run_square_lookup_impl(row)
            else:
                _run_collect_impl(row)
        except BrowserLoopPoisoned:
            # 事件循环中毒：本线程已废，重置实例、任务重新排队、新开线程接手
            log('[BrowserLoop] 检测到 asyncio 循环污染，重启工作线程自愈')
            _reset_browser_instances()
            JOB_Q.put(row)
            _ensure_browser_thread()
            break
        except Exception as e:
            log(f'[BrowserLoop] 未捕获异常: {e}\n{traceback.format_exc()[:800]}')
        try:
            up, logged = BROWSER.health()
            dup, dlogged = DAREN_BROWSER.health()
            _state_set(browser_up=up, logged_in=logged,
                       daren_browser_up=dup, daren_logged_in=dlogged)
        except Exception:
            pass


PRODUCT_URL_PROMPT = '''你是电商商品信息提取器。从抖音电商商品页的标题和正文里提取以下字段，只输出 JSON（不要输出任何其他文字）：
{"name":"商品名","price":"到手价(字符串,带¥)","commission":"佣金(字符串)","commission_rate":"佣金率(字符串,百分数)","sales":"销量(字符串)","shop":"店铺名","category":"类目","shop_score":"店铺体验分(字符串,没有则空)","highlights":"核心卖点(一句话,60字内)","target_crowd":"目标人群(一句话)","coupon":"优惠信息(字符串,没有则空)"}
规则：
1. 只提取页面里明确出现的字段，没有的填空字符串，绝对不要编造数字（尤其价格/佣金/销量）。
2. 页面可能有多个商品，取主商品（标题对应的那个）。
3. 金额保持页面原文格式（如 ¥29.9、29.9元）。'''


def _llm_extract_product(title: str, text: str) -> dict:
    """商品页正文 → 结构化字段。智谱已去掉, 走 kimi → minimax 文字链。"""
    messages = [{'role': 'user', 'content':
                 PRODUCT_URL_PROMPT + f'\n【页面标题】{title}\n【页面正文】\n{text}'}]
    try:
        content = llm_chat_fb(messages, max_tokens=2500, truncate_chars=25000,
                                site=llm_usage.SITE_WORKER_PRODUCT_URL)
    except Exception as e:
        raise RuntimeError(f'AI 提取商品字段失败: {e}')
    raw = _balanced_json(content)
    if raw:
        try:
            d = json.loads(raw)
            if isinstance(d, dict) and d.get('name'):
                return d
        except Exception:
            pass
    raise RuntimeError('AI 提取商品字段失败')


def _run_product_url_impl(row):
    """商品链接采集（团长端浏览器）：打开商品页 → 取正文 → LLM 结构化 → result 落 job。
    result = JSON 字符串：{name,price,commission,commission_rate,sales,shop,category,
    shop_score,highlights,target_crowd,coupon,resolved_url}"""
    cid, url = row['id'], (row.get('url') or '').strip()
    _job_set(cid, status='collecting', stage='启动团长端浏览器', started=time.time())
    log(f'[ProductURL] {cid} 开始商品链接采集: {url}')
    try:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        _job_set(cid, stage='打开商品页')
        page.goto(url, timeout=60000)
        page.wait_for_load_state('domcontentloaded')
        _human_sleep(3, 5)
        resolved = page.url
        try:
            _check_login_state(page)
        except NeedLogin:
            # 短链可能跳到非百应域名（精选联盟详情页也在百应域），仅百应域校验 cookie
            if 'jinritemai.com' in resolved:
                raise
            log(f'[ProductURL] {cid} 非百应域名({resolved})，跳过 cookie 校验')
        _job_set(cid, stage='提取页面内容')
        title = (page.title() or '')[:200]
        text = page.evaluate(
            "() => (document.body ? (document.body.innerText || '') : '')")[:9000]
        if len(text.strip()) < 50:
            raise RuntimeError('页面正文过短，可能是登录墙或页面未加载完成')
        _job_set(cid, stage='AI 提取商品字段')
        fields = _llm_extract_product(title, text)
        fields['resolved_url'] = resolved
        _job_set(cid, status='done', stage='完成',
                 result=json.dumps(fields, ensure_ascii=False))
        log(f'[ProductURL] {cid} 完成: {list(fields.keys())[:12]}')
    except NeedLogin as e:
        err = f'团长端登录态缺失: {e}'
        log(f'[ProductURL] {cid} {err}')
        _job_set(cid, status='need_login', error=err)
    except BrowserLoopPoisoned:
        raise
    except Exception as e:
        err = f'{type(e).__name__}: {e}'
        log(f'[ProductURL] {cid} 失败: {err}\n{traceback.format_exc()[:1200]}')
        try:
            if BROWSER.page:
                _dump_page(BROWSER.page, 'fatal', cid)
        except Exception:
            pass
        _job_set(cid, status='failed', error=err)


# ───────────────── 达人广场扫描 square_scan（AI 员工「抓达人」的手） ─────────────────
# 接口地图 + 风控实测：/Users/qichen/sb-dev/talent-square-probe/FINDINGS.md
# 2026-11-10 有头实测：search_feed_author code=0（headless 克隆 profile 才回 10001010A）。
# ★ 铁律（硬编码在工具层，不靠 prompt）：
#   1. 只丢不造：平台没给的字段留空/0，绝不编造粉丝画像
#   2. 遇 10001010A / 验证码 / 滑块 → 立即停手 + 记录 + 通知管理员，绝不重试
#   3. quota 硬顶 5（传 50 也只执行 5）；条间动作间隔 30-120s 随机；工作时段 9:00-21:00
#   4. a_bogus 为签名参数，无法手工构造请求 → 必须走页面真实交互（goto/点类目）截响应
SQUARE_QUOTA_HARD_CAP = 5
SQUARE_RISK_CODE = '10001010A'
SQUARE_WORK_HOUR_START, SQUARE_WORK_HOUR_END = 9, 21
SQUARE_ADMIN_USER = 'user_7acb72ff'   # 管理员（风控告警通知对象）
SQUARE_DUTY_AGENT = 'emp_xiaotuo'     # 职责行 agent_id（日报回写名片用）
SQUARE_REJECTS_LOG = PROD_DIR / 'data' / 'square_rejects.jsonl'  # 排除判定审计（修订2）
# ★ 陌生采集总闸（2026-12-12 02:5x 老大拍板「先停掉陌生采集，先把采集不出错弄好」）：
#   旗标文件在 = /square-scan 一律拒（保手动 /collect 测试通道不被误伤）；
#   恢复 = 人工删旗标 + 重新 bootstrap xiaotuo-daily 闹钟。三班闹钟同时已卸载
#   （launchctl bootout com.solobrave.xiaotuo-daily）——本闸是 API 层双保险。
SQUARE_SCAN_PAUSE_FLAG = PROD_DIR / 'data' / 'square_scan_pause.flag'


def _square_scan_paused():
    """陌生采集总闸：旗标在 = 停。不猜、不自动恢复。"""
    return SQUARE_SCAN_PAUSE_FLAG.exists()


class SquareRiskBlocked(Exception):
    """达人广场风控拦截信号（10001010A / 验证码 / 滑块）——铁律：立即停手，绝不重试。"""


def _square_quota(value):
    """quota 硬顶 5：任何入参（含 50/负数/非数字）都被压到 [1, 5]。"""
    try:
        q = int(value)
    except (TypeError, ValueError):
        q = SQUARE_QUOTA_HARD_CAP
    return max(1, min(q, SQUARE_QUOTA_HARD_CAP))


def _square_work_hours_ok(now=None):
    """工作时段闸（真人化节奏铁律）：默认本地时间 9:00-21:00。"""
    h = (now or datetime.now()).hour
    return SQUARE_WORK_HOUR_START <= h < SQUARE_WORK_HOUR_END


def _square_assert_not_risk(payload):
    """响应体风控断言：code=10001010A 或 msg 含「风险」→ 抛 SquareRiskBlocked。"""
    code = str((payload or {}).get('code') or '')
    msg = str((payload or {}).get('msg') or '')
    if code == SQUARE_RISK_CODE or '风险' in msg:
        raise SquareRiskBlocked(f'code={code} msg={msg}')


def _square_risk_dom(page):
    """页面 DOM 风控检查：验证码容器 / 滑块 / 风险文案可见 → True。"""
    for sel in ('#captcha_container', '[id*="secsdk"]', '[class*="captcha"]',
                'text=当前环境存在风险', 'text=请完成安全验证', 'text=拖动滑块'):
        try:
            if page.locator(sel).first.is_visible(timeout=1500):
                return True
        except Exception:
            continue
    return False


def _square_scan_author_to_fields(a):
    """search_feed_author 列表元素 → 达人库字段映射。

    ★ 断言样本来自 2026-11-10 真机响应（square-api-dump-headed.json，详见 tests）。
    金额口径：平台原始值为「分」（sale_d30_low=2500000 对应 1.1万粉直播达人
    月结算 ¥1万-2.5万，量级自洽；若为元则 250万-500万/月明显荒谬）。
    只丢不造：平台没给的字段留空/0。
    """
    base = a.get('author_base') or {}
    tag = a.get('author_tag') or {}
    sale = a.get('author_sale') or {}
    contact = a.get('author_contact') or {}
    live = a.get('author_live') or {}
    video = a.get('author_video') or {}
    main_cate = [str(c) for c in (tag.get('main_cate') or [])]
    has_contact = any(contact.get(k) for k in ('phone', 'wechat', 'lark', 'douyin'))
    yuan = lambda v: (int(v or 0)) / 100.0
    remark = {
        'main_sale_type': sale.get('main_sale_type') or '',
        'sale_d30': [yuan(sale.get('sale_d30_low')), yuan(sale.get('sale_d30_high'))],
        'live_settle_30d': [yuan(live.get('sale_low_settle')),
                            yuan(live.get('sale_high_settle'))],
        'video_settle_30d': [yuan(video.get('video_sale_low_settle')),
                             yuan(video.get('video_sale_high_settle'))],
        'live_sessions_30d': live.get('all_live_num_30d') or 0,
        'author_level': base.get('author_level') or 0,
        'high_response_rate': tag.get('high_response_rate') or '',
        'contact_icon': tag.get('contact_icon') or '',
        'author_rec_reasons': tag.get('author_rec_reasons') or [],
    }
    return {
        'name': base.get('nickname') or '',
        'avatar': base.get('avatar') or '',
        'douyin_id': base.get('aweme_id') or '',      # 抖音号（去重键）
        'douyin_uid': base.get('uid') or '',
        'city': base.get('city') or '',
        'level': str(base.get('author_level') or ''),
        'followers': int(base.get('fans_num') or 0),
        'tags': json.dumps(main_cate, ensure_ascii=False),
        'category': '/'.join(main_cate[:3]),
        'contact_wechat': contact.get('wechat') or '',
        'contact_phone': contact.get('phone') or '',
        'remark': json.dumps(remark, ensure_ascii=False),
        'settle_d30_low': yuan(sale.get('sale_d30_low_settle')),
        'settle_d30_high': yuan(sale.get('sale_d30_high_settle')),
        'contact_available': bool(has_contact),
        'main_cate': main_cate,
    }


def _square_pick_by_category(authors, category, quota):
    """客户端兜底筛选：UI 类目点选未生效时，从平台已给的 main_cate 里挑匹配的。
    （数据是平台给的，不是编造；仅作为服务端筛选未生效时的降级，结果里如实标注。）"""
    picked = [a for a in authors
              if category in ((_square_scan_author_to_fields(a).get('main_cate')) or [])]
    return picked[:quota]


def _square_talent_exists(douyin_id):
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        row = conn.execute('SELECT 1 FROM talents WHERE douyin_id = ? LIMIT 1',
                           (douyin_id,)).fetchone()
        return row is not None
    finally:
        conn.close()


def _square_insert_talent(f, source):
    """新达人入库（created_by = square_scan_<日期>，按抖音号去重由调用方先行）。"""
    tid = 'tal_sq_' + uuid.uuid4().hex[:10]
    now = int(time.time() * 1000)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(
            'INSERT INTO talents (id, name, avatar, douyin_id, douyin_uid, city, level, '
            'followers, tags, category, contact_wechat, contact_phone, remark, '
            'created_by, platform, status, cooperation_status, created_at, updated_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (tid, f['name'], f['avatar'], f['douyin_id'], f['douyin_uid'], f['city'],
             f['level'], f['followers'], f['tags'], f['category'],
             f['contact_wechat'], f['contact_phone'], f['remark'],
             source, '抖音', 'active', 'available', now, now))
        conn.commit()
    finally:
        conn.close()
    return tid


def _square_talent_id_by_douyin(douyin_id):
    """按抖音号取 talents.id；无命中 ⇒ ''（双写/改判定位用，不动查重语义）。"""
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        row = conn.execute('SELECT id FROM talents WHERE douyin_id = ? LIMIT 1',
                           (douyin_id,)).fetchone()
        return row[0] if row else ''
    finally:
        conn.close()


def _square_double_write_rec(tid, name, snapshot, mode):
    """decide 时双写 B 表（单1① 2026-11-23）：判定即结构化落库，不依赖日报交付
    （与 report 时兜底解析器两层互补——源头写 + 交付时防线）。

    mode='upsert'（verdict=值得联系）：INSERT OR REPLACE，rec_id=rec_{ymd}_{tid}
      同日同人幂等；reason_text 走 _square_canonical_reason 单一出口；
      run_id 锚本班最近完成的 ssq_ 扫描 job（判据②口径）。
    mode='delete'（verdict=存疑/排除改判）：删当日行，保「B 表=当日值得联系集合」。
    任何失败只记日志——判定主流程不被 B 表写阻断。
    """
    try:
        now_ms = int(time.time() * 1000)
        import datetime as _dt
        ymd = _dt.datetime.now().strftime('%Y%m%d')
        ymd_dash = _dt.datetime.now().strftime('%Y-%m-%d')
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        try:
            if mode == 'delete':
                conn.execute('DELETE FROM talent_recommendations WHERE rec_id = ?',
                             (f'rec_{ymd}_{tid}',))
                conn.commit()
                return
            rid = _square_latest_scan_job_id()
            rec = {'talent_id': tid, 'talent_name': name,
                   'reason_text': '', 'snapshot': snapshot or {}}
            rows = _square_normalize_recs([rec], now_ms, rid)
            if not rows:
                return
            conn.execute(
                'INSERT OR REPLACE INTO talent_recommendations '
                '(rec_id, rec_date, talent_id, talent_name, matched_rules, reason_text, '
                ' snapshot_json, pipeline_status, run_id, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (rows[0][0], rows[0][1], rows[0][2], rows[0][3], rows[0][4],
                 rows[0][5], rows[0][6], 'recommended', rows[0][7],
                 rows[0][8], rows[0][9]))
            conn.commit()
            log(f'[SquareDecide] 双写B表 {name}（{tid}）← {ymd_dash} rid={rid or "NULL"}')
        finally:
            conn.close()
    except Exception as e:
        log(f'[SquareDecide] 双写B表失败（不阻断判定）: {tid}: {e}')


def _square_notify_admin(title, content):
    """风控告警 → notifications 表（管理员），失败只记日志不阻塞主流程。"""
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        try:
            conn.execute(
                'INSERT INTO notifications (id, user_id, agent_id, type, title, content, '
                'read, created_at) VALUES (?,?,?,?,?,?,0,?)',
                ('notif_' + uuid.uuid4().hex[:12], SQUARE_ADMIN_USER, '',
                 'task_reminder', title, content, int(time.time() * 1000)))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log(f'[SquareScan] 告警通知写入失败（不阻塞主流程）: {e}')


# ─────────── 修订2（2026-11-10 增量派单）：员工驱动——小拓 agent 自己判定/交付 ───────────
# xiaotuo_daily.py 退化为闹钟；活儿由 agent 回路完成：/square-scan?decide=1 只收集候选
# （不入库）→ agent 逐个判定 → /square-decide 入库或排除 → /square-report 自己交日报。
def _square_decide(payload):
    """单个候选的判定落库。返回 (dict, http_code)。纯 DB 操作，无浏览器。

    verdict=排除 → 不入库，记 square_rejects.jsonl 审计；
    verdict=值得联系|存疑 → 按抖音号去重入库，square_judgment（含一句话理由）写进 remark。
    """
    cand = payload.get('candidate') or {}
    verdict = str(payload.get('verdict') or '').strip()
    reason = str(payload.get('reason') or '').strip()[:200]
    if verdict not in ('值得联系', '存疑', '排除'):
        return ({'ok': False,
                 'error': f'verdict 必须是 值得联系/存疑/排除，收到 {verdict!r}'}, 400)
    did = str(cand.get('抖音号') or '').strip()
    name = str(cand.get('昵称') or '').strip()
    if not did or not name:
        return ({'ok': False, 'error': 'candidate 缺抖音号或昵称（缺一不入库）'}, 400)
    now_ms = int(time.time() * 1000)
    settle = cand.get('30天结算额')
    settle_low = float(settle[0]) if isinstance(settle, list) and len(settle) == 2 else 0.0
    settle_high = float(settle[1]) if isinstance(settle, list) and len(settle) == 2 else 0.0
    cate = cand.get('主推类目')
    main_cate = [str(c) for c in cate] if isinstance(cate, list) else [str(cate or '')]
    try:
        followers = int(cand.get('粉丝指数') or 0)
    except (TypeError, ValueError):
        followers = 0
    snapshot = {'主推类目': main_cate, '30天结算额': [settle_low, settle_high],
                '粉丝指数': followers}
    tid_existing = _square_talent_id_by_douyin(did)
    # ★ 商家号硬闸（P2 隔离 2026-11-23，谓词单一真源 tools/talent_merchant）：
    # 名字是公司/店名形态 ⇒ 永不进 B 表推荐位（老大口径「公司名或店名直接 pass」）。
    # 不丢弃：入库照入、remark 打标；返回 merchant:true 让 agent 改判排除。
    _is_merchant = bool(_talent_merchant and _talent_merchant.is_merchant_name(name))
    if verdict == '排除':
        try:
            with open(SQUARE_REJECTS_LOG, 'a', encoding='utf-8') as fp:
                fp.write(json.dumps({'at': now_ms, 'verdict': verdict, 'reason': reason,
                                     'candidate': cand}, ensure_ascii=False) + '\n')
        except Exception as e:
            log(f'[SquareDecide] 排除审计日志失败（不阻断）: {e}')
        if tid_existing:
            _square_double_write_rec(tid_existing, name, None, 'delete')
        return ({'ok': True, 'inserted': False, 'verdict': verdict,
                 'merchant': _is_merchant}, 200)
    if tid_existing:
        if verdict == '值得联系':
            if not _is_merchant:
                _square_double_write_rec(tid_existing, name, snapshot, 'upsert')
        else:   # 存疑改判：当日推荐位撤下（B 表=当日值得联系集合）
            _square_double_write_rec(tid_existing, name, None, 'delete')
        return ({'ok': True, 'inserted': False, 'duplicate': True,
                 'verdict': verdict}, 200)
    # ── 采集准入三闸·扫描侧（老大 12-12 02:5x 拍板两档制，dq_f20d82a41fd5）──
    # 只对新人生效（已入库行走 duplicate 路径，另由重采三闸把守）。
    # 第一档：类目明确不在宽口径 / 粉丝明确低于准入线 → 直接不入库 +
    #   square_rejects 审计——省的不止存储，还有后续分层/清洗/采集全链成本；
    # 第二档：字段缺失（扫描列表页拿不到）→ 照入，打 admission_pending 进待确认区。
    # 闸只拦「正面证据不满足」，不猜（collect_admission 单一真源，与重采三闸同规则）。
    _admission_pending = False
    try:
        import collect_admission as _adm
        _cat_str = '/'.join([c for c in main_cate if c][:3])
        _ok, _reasons = _adm.gate(category=_cat_str, followers=followers or None,
                                  name=name, updated_at_ms=None, now_ms=None)
        if not _ok:
            _why = '；'.join(_reasons)
            log(f'[SquareDecide] 准入闸拦截（不入库）: {name} — {_why}')
            try:
                with open(SQUARE_REJECTS_LOG, 'a', encoding='utf-8') as fp:
                    fp.write(json.dumps({'at': now_ms, 'verdict': '准入闸拦截',
                                         'reason': _why, 'candidate': cand},
                                        ensure_ascii=False) + '\n')
            except Exception as e:
                log(f'[SquareDecide] 闸拦审计日志失败（不阻断）: {e}')
            return ({'ok': True, 'inserted': False, 'gated': True,
                     'gate_reasons': _reasons, 'merchant': _is_merchant}, 200)
        _admission_pending = (not _cat_str) or not followers
    except Exception as _ge:
        log(f'[SquareDecide] 准入闸异常（放行不阻塞入库，按待确认处理）: {_ge}')
        _admission_pending = True
    # 只丢不造：候选 item 里只有摘要字段，remark 不带平台明细（scan 全量模式才有）
    remark = {
        'sale_d30': [settle_low, settle_high],
        'square_judgment': {'verdict': verdict, 'reason': reason,
                            'judged_at': now_ms, 'judged_by': SQUARE_DUTY_AGENT},
    }
    if _admission_pending:
        remark['admission_pending'] = True   # 闸第二档：字段缺失照入，进待确认区
    if _is_merchant:
        remark['merchant'] = True   # 商家号标记（不删只标，默认排除推荐/触达/匹配池）
    f = {
        'name': name, 'avatar': '', 'douyin_id': did,
        'douyin_uid': str(cand.get('达人ID') or ''),
        'city': str(cand.get('城市') or ''), 'level': str(cand.get('达人等级') or ''),
        'followers': followers,
        'tags': json.dumps(main_cate, ensure_ascii=False),
        'category': '/'.join([c for c in main_cate if c][:3]),
        'contact_wechat': '', 'contact_phone': '',
        'remark': json.dumps(remark, ensure_ascii=False),
    }
    tid = _square_insert_talent(f, 'square_scan_' + datetime.now().strftime('%Y%m%d'))
    if verdict == '值得联系' and not _is_merchant:
        _square_double_write_rec(tid, name, snapshot, 'upsert')
    log(f'[SquareDecide] 入库 {name}（{did}）← {verdict}：{reason[:40]}')
    if _is_merchant:
        log(f'[SquareDecide] 商家号标记 {name}（{did}）← 不入推荐位')
    return ({'ok': True, 'inserted': True, 'talent_id': tid,
             'verdict': verdict, 'merchant': _is_merchant}, 200)


def _wan(v) -> str:
    """金额/粉丝数的万/元归一口径（≥1万 ⇒ X.X万，否则元；只格式化不造数）。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ''
    if v <= 0:
        return ''
    if v >= 10000:
        return f'{round(v / 10000, 1):g}万'
    return f'{v:g}元'


_REASON_NOISE_RE = re.compile(r'[；;]?\s*联系方式(来源)?=[^；;，,]*')


def _square_strip_reason_noise(s: str) -> str:
    """剥掉推荐理由噪音尾巴（「联系方式(来源)=未披露」——私信触达路径下这句话
    对商务是减分项，11-20 协调边质检：13/13 全带）。"""
    return _REASON_NOISE_RE.sub('', s or '').strip('；; ，,').strip()


_SQ_REC_HEAD_RE = re.compile(r'每日推荐\s*(\d+)\s*人')
_CANON_HEAD_RE = re.compile(r'^[#>\s]*【?每日推荐】?', re.M)


def _square_ensure_canonical_section(detail, recs):
    """正文缺 canonical「每日推荐」段时按 --rec 名单确定性补齐（dq_ab39888f5c49）。

    11-20 任务书改版后 agent 正文丢段（11-23 13:30 班实证）→ 验收检查1红/对拍2c
    空转。修法 = 系统组装兜底（单一出口，同「理由由系统组装」原则）：
    段形态与任务书钉死的一致——序号. 昵称（talent_id）｜一句话理由；
    与验收 extract_section 的行形态/对拍口径逐字兼容（条目行=序号行）。
    段尾注记行是非条目行，天然截断收集，不产生幻条目。"""
    if _CANON_HEAD_RE.search(detail or ''):
        return detail
    lines = []
    for i, r in enumerate(list(recs or [])[:15], 1):
        name = str(r.get('talent_name') or r.get('昵称') or '').strip()
        tid = str(r.get('talent_id') or '').strip()
        reason = str(r.get('reason_text') or '').strip()
        lines.append(f'{i}. {name}（{tid}）｜{reason}' if reason
                     else f'{i}. {name}（{tid}）')
    if not lines:
        return detail
    sec = ('【每日推荐】\n' + '\n'.join(lines)
           + '\n（本段由系统按 --rec 名单确定性组装：agent 原文缺 canonical 段，'
             '验收对拍锚补齐）')
    return f'{detail}\n{sec}' if detail else sec
_SQ_REC_LINE_RE = re.compile(
    r'^\s*\d+\s*[.、)]\s*(?P<name>.+?)[（(](?P<tid>tal_[A-Za-z0-9_]+)[）)]'
    r'\s*[｜|]\s*(?P<reason>.+?)\s*$')
_SQ_TODO_LINE_RE = re.compile(r'待触达清单[^：:]*[：:]\s*(?P<body>.+?)\s*$')
_SQ_ITEM_NUM_RE = re.compile(r'^\s*\d+\s*[.、)]\s*(?P<body>.+?)\s*$')
_SQ_ITEM_TID_RE = re.compile(r'[（(]\s*(tal_[A-Za-z0-9_]+)\s*[）)]')
# 累积清单日期锚（「11-20及以前6位」「11-21 09:30班4位」）：出现即整段拒解析
_SQ_CUM_MARK_RE = re.compile(r'\d{2}-\d{2}\s*及以前|\d{2}-\d{2}(\s+\d{2}:\d{2})?\s*班')


def _square_talent_verdict(conn, tid):
    """读 talents.remark.square_judgment.verdict（台账单一真源）；无台账/解析失败 ⇒ ''。"""
    try:
        row = conn.execute('SELECT remark FROM talents WHERE id = ?', (tid,)).fetchone()
        if not row or not row[0]:
            return ''
        rm = json.loads(row[0])
        sj = rm.get('square_judgment')
        return str(sj.get('verdict') or '').strip() if isinstance(sj, dict) else ''
    except Exception:
        return ''


def _square_resolve_talent_id(conn, name):
    """待触达清单按名定位达人：精确名 → 唯一前缀（报告名可能是库名截断，如
    「元宝团子」← 库名「元宝团子（品牌绑链接先看简介～」）。多义/无命中 ⇒ ''
    （宁可漏挂不可错挂，同名歧义直接跳过交日志）。"""
    name = (name or '').strip()
    if not name:
        return ''
    try:
        row = conn.execute('SELECT id FROM talents WHERE name = ?', (name,)).fetchone()
        if row:
            return row[0]
        rows = conn.execute(
            'SELECT id FROM talents WHERE name LIKE ? ORDER BY created_at DESC LIMIT 2',
            (name + '%',)).fetchall()
        if len(rows) == 1:
            return rows[0][0]
        if len(rows) > 1:
            log(f'[SquareReport] 达人名前缀多义，跳过: {name}')
    except Exception as e:
        log(f'[SquareReport] 达人名反查失败: {name}: {e}')
    return ''


def _square_recs_from_report_text(detail, conn):
    """落库兜底解析器（①号单 2026-11-23，协调边派单包）：payload recommendations
    为空数组时，从日报正文 canonical 段解析推荐名单，走同一 _square_normalize_recs
    落 B 表——修「AI 不传数组 ⇒ B 表恒空」的投递语义盲区（11-20~11-23 四天实证）。

    解析优先级（都是确定性文本结构，不猜散文）：
    1.「每日推荐 N 人」编号段（N>0）：`1. 名字（tal_sq_xxx）｜理由` 逐行直取
      （tal id 自带自证，无需查库）；
    2.「待触达清单」（编号项或顿号名单）：id 缺失的按名反查 talents；判定以
      talents.remark.square_judgment.verdict 为准（库是单一真源）——非「值得联系」
      跳过；累积清单（含「11-20及以前」「今日累计」等日期锚）一律不解析，防把
      跨班汇总当本班名单（11-22 18:03 实证）；
    3. 都没有 ⇒ []（零人守卫：正文无推荐段 ⇒ 零行，不造数）。
    """
    if not detail or conn is None:
        return []
    lines = str(detail).splitlines()
    # 路径 1：每日推荐编号段
    recs = []
    in_section = False
    for ln in lines:
        if not in_section:
            if _SQ_REC_HEAD_RE.search(ln):
                in_section = True
            continue
        if not ln.strip():
            break
        lm = _SQ_REC_LINE_RE.match(ln)
        if not lm:
            break
        recs.append({
            'talent_id': lm.group('tid'),
            'talent_name': lm.group('name').strip(),
            'reason_text': lm.group('reason').strip(),
            'snapshot': {},
        })
    if recs:
        return recs
    # 路径 2：待触达清单（「每日推荐 0 人」或无定段时的本班名单）
    for ln in lines:
        tm = _SQ_TODO_LINE_RE.search(ln)
        if not tm:
            continue
        body = tm.group('body')
        items = [raw.strip().rstrip('。').strip()
                 for raw in re.split(r'[；;]', body) if raw.strip()]
        if any(_SQ_CUM_MARK_RE.search(it) for it in items):
            return []                       # 累积清单不是本班名单（11-22 实证）
        out = []
        for item in items:
            if '今日累计' in item:           # 同线尾巴（11-20 17:30 班实证），只取本班
                continue
            nm = _SQ_ITEM_NUM_RE.match(item)
            if nm:
                item = nm.group('body').strip()
            head = re.split(r'[（(｜|]', item)[0]
            if not _SQ_ITEM_TID_RE.search(item) and '、' in head:
                # 顿号名单：一个分项多人（11-20 两班改档版格式），逐名解析。
                # 判定限名字头部——理由里的顿号（如「下沿1万、粉丝3.1万」）不拆
                for name in item.split('、'):
                    rec = _square_todo_rec(conn, name.strip(), '')
                    if rec:
                        out.append(rec)
                continue
            tk = _SQ_ITEM_TID_RE.search(item)
            tid = tk.group(1) if tk else ''
            name = (item[:tk.start()].strip() if tk
                    else re.split(r'[（(｜|]', item)[0].strip())
            reason = re.split(r'[｜|]', item, 1)[1].strip() if re.search(r'[｜|]', item) else ''
            rec = _square_todo_rec(conn, name, reason, tid)
            if rec:
                out.append(rec)
        return out
    return []


def _square_todo_rec(conn, name, reason, tid=''):
    """待触达清单单项 → rec dict；定位失败或台账 verdict 非「值得联系」 ⇒ None
    （跳过并记日志，宁可漏挂不可错挂）。"""
    if not tid:
        tid = _square_resolve_talent_id(conn, name)
    if not tid:
        log(f'[SquareReport] 待触达清单跳过（无法定位达人）: {name}')
        return None
    verdict = _square_talent_verdict(conn, tid)
    if verdict != '值得联系':
        log(f'[SquareReport] 待触达清单跳过（台账 verdict={verdict or "无"}）: {name}')
        return None
    return {'talent_id': tid, 'talent_name': name,
            'reason_text': reason, 'snapshot': {}}


def _square_recs_from_shift_judgments(conn, run_id):
    """rec 来源第三层（dq_46a10c818b8e，2026-11-23 晚）：读本班 square_judgment
    判定数据（decide 双写真源）组装推荐名单。17:30 班掉链实证：agent 未传
    --rec + 判定人正文「无法定位达人」被解析器全跳 ⇒ 日报无段、B 表零行，
    而判定数据（verdict=值得联系）早已落库——只是日报/B 表链没读它。

    「本班」窗口：judged_at ≥ max(本班 job started, 今日 00:00)——不跨班捞人
    （早班判定不会塞进晚班日报）；跨重启 job 不在内存时下界退化为今日 00:00
    （同日约束仍在，最多捞今天的跨班判定，诚实可溯）。matched_rules 不 set
    （宁空勿编，归一化层会置 []）。
    """
    if not str(run_id or '').startswith('ssq_'):
        return []
    import datetime as _dt
    try:
        with _job_lock:
            started = (JOBS.get(run_id) or {}).get('started') or 0
    except Exception:
        started = 0
    day0_ms = int(_dt.datetime.combine(
        _dt.date.today(), _dt.time()).timestamp() * 1000)
    lower = max(int(started), day0_ms)
    out = []
    try:
        talent_rows = conn.execute(
            'SELECT id, name, followers, category, remark FROM talents'
        ).fetchall()
    except Exception as _e:
        log(f'[SquareReport] 第三层判定数据读取失败（不阻断日报）: {_e}')
        return []
    for tid, name, followers, category, remark in talent_rows:
        try:
            sj = (json.loads(remark or '{}') or {}).get('square_judgment') or {}
        except Exception:
            continue
        if sj.get('verdict') != '值得联系':
            continue
        if int(sj.get('judged_at') or 0) < lower:
            continue
        rm = {}
        try:
            rm = json.loads(remark or '{}') or {}
        except Exception:
            pass
        out.append((int(sj.get('judged_at') or 0), {
            'talent_id': tid, 'talent_name': name,
            'reason_text': str(sj.get('reason') or '').strip(),
            'snapshot': {
                'sale_d30': rm.get('sale_d30'),
                'tags': [category] if category else [],
                'followers': followers,
            },
        }))
    out.sort(key=lambda x: x[0])            # 判定时间序：先判先得（确定性）
    return [r for _, r in out[:5]]          # 规格钉死 5 人（归一化层还有一道闸）


def _square_report_rec_source(recommendations, detail, conn, run_id=''):
    """落库来源裁决（①号单 2026-11-23 + 第三层 dq_46a10c818b8e 11-23 晚）：
    优先级 payload > 正文解析 > 本班 square_judgment 判定数据（第三层）；三层
    全空 ⇒ ([], 'none')——保证「正文有推荐 ⇒ B 表有行」，且不造数。
    """
    if recommendations:
        return list(recommendations), 'payload'
    recs = _square_recs_from_report_text(detail, conn)
    if recs:
        return recs, 'report_text'
    recs = _square_recs_from_shift_judgments(conn, run_id)
    return recs, ('shift_judgments' if recs else 'none')


def _square_canonical_reason(rec: dict) -> str:
    """推荐理由单一出口（单B 2026-11-20，dq 见交接单）：B 表 reason_text 由本函数
    确定性组装，模型不再自由发挥（11-19/11-20 两班两套模板并存的根因就是直存原文）。

    - 真值只从 snapshot 结构化字段取（主推类目/30天结算额/粉丝指数），只丢不造；
    - 模型原文不再进 reason_text，留痕 snapshot['model_reason']（审计可溯）；
    - 噪音（联系方式可得性）永不入正文（_square_strip_reason_noise）；
    - 真洞察位接口：rec['insight'] 非空时追加「看点：…」（给「看出来的洞察」
      留的位——11-20 质检 0/13 条真洞察，位先留、内容靠模型长出来）；
    - snapshot 无任何结构化真值 ⇒ 回退去噪后的模型原文（不空发，也不编）。
    """
    snap = rec.get('snapshot') if isinstance(rec.get('snapshot'), dict) else {}
    parts = []
    cats = snap.get('主推类目')
    if isinstance(cats, (list, tuple)) and [c for c in cats if c]:
        parts.append('、'.join(str(c) for c in cats if c) + '主推')
    settle = snap.get('30天结算额')
    if isinstance(settle, (list, tuple)) and settle and settle[0]:
        lo = _wan(settle[0])
        hi = _wan(settle[1]) if len(settle) > 1 else ''
        if lo:
            parts.append(f'30天结算{lo}-{hi}' if hi and hi != lo
                         else f'30天结算{lo}')
    fol = _wan(snap.get('粉丝指数'))
    if fol:
        parts.append(f'粉丝{fol}')
    base = '，'.join(parts)[:400]
    insight = str(rec.get('insight') or '').strip()
    if base and insight:
        base = f'{base}；看点：{insight[:80]}'
    if not base:
        base = _square_strip_reason_noise(str(rec.get('reason_text') or '').strip())
    return base[:500]


def _square_normalize_recs(recs, now_ms, run_id=''):
    """推荐条目归一化（③号单 2026-11-15；P2-④ 2026-11-16 口径整改；单B 2026-11-20 理由单一出口）：
    铁律（§143）：matched_rules 宁可少存不可编造；reason_text 由
    _square_canonical_reason 确定性组装（模型原文留痕 snapshot['model_reason']）；
    snapshot_json 只保留 dict（勿全表快照）。
    P2-④ 整改：①rec_date 毫秒串 → 'YYYY-MM-DD'（同人读友好，验收脚本直等匹配）；
    ②run_id 从 payload/轨迹兜底回填（不再恒空——留空行反推时无法回溯交付班）。"""
    import datetime as _dt
    day = _dt.datetime.fromtimestamp(now_ms / 1000).date()
    ymd = day.strftime('%Y%m%d')
    ymd_dash = day.strftime('%Y-%m-%d')
    rows = []
    for r in (recs or [])[:5]:                      # 规格钉死 5 人，多退
        if not isinstance(r, dict):
            continue
        tid = str(r.get('talent_id') or '').strip()
        if not tid:
            continue
        rules = r.get('matched_rules')
        if not isinstance(rules, list):
            rules = []                               # 编造不如空存（审计探针视角）
        snap = r.get('snapshot')
        if isinstance(snap, dict):
            snap = dict(snap)
            model_reason = str(r.get('reason_text') or '').strip()
            if model_reason:
                # 单B：模型原文不再直写 B 表，留痕 snapshot（审计可溯「它当时说了什么」）
                snap['model_reason'] = model_reason[:300]
        rows.append((
            f'rec_{ymd}_{tid}',                      # rec_id：同日去重键的一半
            ymd_dash, tid,
            str(r.get('talent_name') or '').strip()[:100],
            json.dumps(rules, ensure_ascii=False)[:2000],
            _square_canonical_reason(r),
            (json.dumps(snap, ensure_ascii=False)[:4000] if isinstance(snap, dict) else None),
            (str(run_id).strip() or None),
            now_ms, now_ms,
        ))
    return rows


SQUARE_ANCHOR_FILE = PROD_DIR / 'data' / 'square_scan_anchor.json'


def _square_anchor_save(cid):
    """扫描完成锚落盘（跨重启桥，11-19 §191）：worker 重启/哨兵 kickstart 会清空
    内存 JOBS——11-19 13:31 班内重启实证：scan 在旧进程完成、report 落新进程，
    run_id 断锚落 NULL。落盘锚是本进程 JOBS 无 done ssq 时的唯一后备，带日期闸。"""
    try:
        SQUARE_ANCHOR_FILE.write_text(json.dumps({
            'cid': cid, 'date': datetime.now().strftime('%Y-%m-%d'),
            'ts': int(time.time() * 1000)}, ensure_ascii=False))
    except Exception:
        pass


def _square_anchor_load():
    """读落盘锚；非今日一律作废（防前班/昨天的锚污染今天的班）。"""
    try:
        d = json.loads(SQUARE_ANCHOR_FILE.read_text())
        if d.get('date') == datetime.now().strftime('%Y-%m-%d'):
            cid = str(d.get('cid') or '')
            if cid.startswith('ssq_'):
                return cid
    except Exception:
        pass
    return ''


def _square_latest_scan_job_id():
    """本进程最近完成的 ssq_ 广场扫描 job id（B 表 run_id 锚，11-19 口径统一）。

    为什么不用 openclaw 轨迹 UUID（旧 _square_latest_run_id 的做法）：
    日报头 run= 锚的是 scan job（ssq_ 系，判据②对拍锚点），B 表写 turn UUID
    ⇒ 两侧「真实 run」口径分叉，11-19 首班对拍第一天就抓红。锚定优先级：
    本进程 JOBS 表（done 的 ssq_，取最近 started）→ 落盘锚（跨重启桥，只信今天）
    → ''（落 NULL——宁缺不编造，绝不再退化成 UUID）。
    """
    try:
        with _job_lock:
            items = [(v.get('started') or 0, cid)
                     for cid, v in JOBS.items()
                     if str(cid).startswith('ssq_') and v.get('status') == 'done']
    except Exception:
        return _square_anchor_load()
    if not items:
        return _square_anchor_load()
    items.sort()
    return items[-1][1]


def _square_write_report(summary, detail, agent_id=SQUARE_DUTY_AGENT, recommendations=None, run_id=''):
    """日报交付（②主管协同位 2026-11-10）：
    - notifications → 管理员（原有）
    - 抄送主管（emp_duties.supervisor_agent_id）：notifications 留痕 + openclaw 会话投递
      （旁路：任何一步失败只记日志，不阻断日报主交付）
    - 升级触发器：「值得联系=0」连续 ≥2 天 → 主管+管理员升级通知，zero_streak 闩锁清零
    - emp_duties.last_run_* / zero_streak 同事务回写
    """
    now_ms = int(time.time() * 1000)
    today = datetime.now().strftime('%m月%d日')
    supervisor_id = ''
    escalation = False
    duty_name = '员工'
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    try:
        row = conn.execute(
            'SELECT supervisor_agent_id, zero_streak, duty_name FROM emp_duties WHERE agent_id = ?',
            (agent_id,)).fetchone()
        supervisor_id = (row[0] or '') if row else ''
        streak = int(row[1] or 0) if row else 0
        duty_name = (row[2] or duty_name) if row else duty_name
        # run_id 锚定（P2-④ 口径不变）提前算：rec 来源第三层需要本班 job
        # 窗口下界（JOBS[run_id].started），且原计算块在落库段——两处合一。
        rid = str(run_id or '').strip()
        if rid and not rid.startswith('ssq_'):
            rid = ''
        if not rid:
            rid = _square_latest_scan_job_id()
        # 落库来源裁决（①号单 2026-11-23 + 第三层 dq_46a10c818b8e）：payload >
        # 正文解析 > 本班判定数据——「AI 不传数组 ⇒ B 表恒空」的投递语义盲区修复。
        # 须在触达卡组装与落库之前解析（此时 detail 还未拼接触达卡段，正文是干净
        # 的 canonical 段）。
        rec_source = 'payload'
        recs_for_db = list(recommendations) if recommendations else []
        if agent_id == SQUARE_DUTY_AGENT:
            recs_for_db, rec_source = _square_report_rec_source(
                recommendations, detail, conn, rid)
            if rec_source == 'report_text':
                log(f'[SquareReport] 推荐来源=正文解析（payload 空，兜底解析器 {len(recs_for_db)} 人）')
            elif rec_source == 'shift_judgments':
                log(f'[SquareReport] 推荐来源=本班判定数据（payload 空+正文无可解析，'
                    f'第三层 {len(recs_for_db)} 人）')
        # canonical「每日推荐」段系统兜底（dq_ab39888f5c49，11-23）：正文缺段时
        # 按名单确定性组装——验收检查1/对拍2c 的锚不许靠模型自觉。须在触达卡
        # 组装之前（段要贴着正文，卡片是另一段）。
        if agent_id == SQUARE_DUTY_AGENT and recs_for_db:
            new_detail = _square_ensure_canonical_section(detail, recs_for_db)
            if new_detail != detail:
                log(f'[SquareReport] canonical「每日推荐」段系统补齐 {len(recs_for_db)} 人'
                    f'（agent 原文缺段）')
                detail = new_detail
        # 触达卡 v2（2026-11-18，dq_556ca64c241c）：日报正文追加「达人+匹配品+佣金」
        # 三联卡——确定性组装（outreach_card 直读 DB），不靠模型自觉。
        # 只认小拓（与 B 表同闸）：别的 agent 的日报不加卡。
        if agent_id == SQUARE_DUTY_AGENT and recs_for_db:
            try:
                from daren_cockpit.tools import outreach_card as _oc
                card = _oc.build_outreach_cards(conn, recs_for_db)
                if card:
                    detail = f'{detail}\n{card}'
                    log('[SquareReport] 触达卡 v2 已组装（带品建议段）')
            except Exception as _e:
                log(f'[SquareReport] 触达卡组装失败（不阻断日报）: {_e}')
        m = re.search(r'值得联系\s*(\d+)', summary or '')
        worthy = int(m.group(1)) if m else None
        new_streak = streak + 1 if worthy == 0 else 0
        escalation = worthy == 0 and new_streak >= 2   # 连续第二天无果 ⇒ 升级
        if escalation:
            new_streak = 0                               # 闩锁：通知一次，等下次有果才重新累计
        conn.execute(
            'INSERT INTO notifications (id, user_id, agent_id, type, title, content, '
            'read, created_at) VALUES (?,?,?,?,?,?,0,?)',
            ('notif_' + uuid.uuid4().hex[:12], SQUARE_ADMIN_USER, agent_id,
             'task_reminder', f'{duty_name}日报 · {today}', detail, now_ms))
        if supervisor_id:
            conn.execute(
                'INSERT INTO notifications (id, user_id, agent_id, type, title, content, '
                'read, created_at) VALUES (?,?,?,?,?,?,0,?)',
                ('notif_' + uuid.uuid4().hex[:12], SQUARE_ADMIN_USER, supervisor_id,
                 'task_reminder', f'【抄送】{duty_name}日报 · {today}', detail, now_ms))
        if escalation:
            esc = (f'{duty_name}连续 2 天日报「值得联系=0」'
                   f'（{today} 摘要：{summary[:200]}）。建议主管在群里 @{duty_name} 追问原因或调整类目/配额。')
            for uid, aid in ((SQUARE_ADMIN_USER, agent_id), (SQUARE_ADMIN_USER, supervisor_id)):
                conn.execute(
                    'INSERT INTO notifications (id, user_id, agent_id, type, title, content, '
                    'read, created_at) VALUES (?,?,?,?,?,?,0,?)',
                    ('notif_' + uuid.uuid4().hex[:12], uid, aid,
                     'escalation', f'⚠️ 小拓拓展升级 · {today}', esc, now_ms))
        conn.execute(
            'UPDATE emp_duties SET last_run_at = ?, last_run_summary = ?, zero_streak = ?, '
            'updated_at = ? WHERE agent_id = ?',
            (now_ms, summary, new_streak, now_ms, agent_id))
        # ③号单：「每日推荐 5 人」落 B 表（与日报同事务——日报交了推荐才算交，
        # 防「推荐写了日报没交」的半吊子状态）。rec_id 含日期 ⇒ 同日重投幂等覆盖。
        # 只认小拓（SQUARE_DUTY_AGENT）——别的 agent 走 /square-report 不 contaminates B 表。
        # P2-④: run_id 锚定链（11-19 口径统一修订，判据②对拍抓出口径分叉）：
        #   payload run_id（须 ssq_ 前缀，防 turn UUID 等异锚混入）→ 本进程最近
        #   完成的 ssq_ 扫描 job → 真没有则落 NULL。★ 永不写 openclaw turn UUID
        #   （11-19 实锤：UUID 进 B 表导致日报头 ssq_ 与库 UUID 对拍红）。
        #   （rid 已在上方 rec 来源裁决前算好，此处直接用。）
        rec_rows = (_square_normalize_recs(recs_for_db, now_ms, rid)
                    if agent_id == SQUARE_DUTY_AGENT else [])
        for row in rec_rows:
            conn.execute(
                'INSERT OR REPLACE INTO talent_recommendations '
                '(rec_id, rec_date, talent_id, talent_name, matched_rules, reason_text, '
                ' snapshot_json, pipeline_status, run_id, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (row[0], row[1], row[2], row[3], row[4], row[5], row[6],
                 'recommended',  # P2-④③: 初值 recommended（入库即待商务跟进，非 pending）
                 row[7], row[8], row[9]))
        if rec_rows:
            log(f'[SquareReport] 推荐落库 {len(rec_rows)} 条 → talent_recommendations')
        conn.commit()
    finally:
        conn.close()
    # 抄送主管的 openclaw 会话投递（旁路）：让她拿到上下文，能在群里 @小拓 追问
    if supervisor_id:
        _square_deliver_to_agent(supervisor_id,
                                 f'【抄送】{duty_name}日报（{today}）：{summary}。'
                                 f'你是他的主管，详情见系统通知；如需追问可在群聊里 @{duty_name}。')


def _square_deliver_to_agent(agent_id, message):
    """往 agent 的 openclaw 会话投递一条消息（fire-and-forget，失败只记日志）。

    与 xiaotuo_daily 同款 node PATH 修复：launchd 环境没有 node，必须前置探测到的
    node 目录，否则 CLI 退出码 127（§92.3 教训）。
    """
    node_dirs = [p for p in ('/opt/homebrew/bin', '/usr/local/bin')
                 if (Path(p) / 'node').exists()]
    env = os.environ.copy()
    env['PATH'] = ':'.join(node_dirs + [env.get('PATH', '')]).rstrip(':')
    try:
        subprocess.Popen(
            ['openclaw', 'agent', '--agent', agent_id, '--message', message,
             '--json', '--timeout', '300'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        log(f'[SquareReport] 已投递主管会话 {agent_id}')
    except Exception as e:
        log(f'[SquareReport] 主管会话投递失败（不阻断）: {e}')


def _square_wait_initial_list(page):
    """进达人广场，等页面自己发出 search_feed_author 响应（带 a_bogus 签名）。
    正常 goto 即触发；SPA 停在同路由 goto 不重发时，降级 reload 再触发一次。"""
    try:
        with page.expect_response(lambda r: 'search_feed_author' in r.url,
                                  timeout=90000) as ri:
            page.goto(BUYIN_SQUARE, timeout=90000)
        return ri.value
    except Exception:
        with page.expect_response(lambda r: 'search_feed_author' in r.url,
                                  timeout=90000) as ri:
            page.reload()
        return ri.value


def _square_select_category(page, category):
    """按主推类目搜索（搜索框 placeholder 明确支持「主推类目」检索，2026-11-10 探针14 实证：
    搜「鞋靴箱包」total 1092→504 且结果强相关）。搜索走页面真实请求（自动带 a_bogus 签名）。
    注意：搜索是相关度排序（会命中昵称含类目的达人），调用方再用 main_cate 客户端精选。
    失败 → 返回 None（调用方降级为未过滤列表 + main_cate 筛选）。"""
    try:
        inp = page.locator('input[placeholder*="主推类目"]').first
        inp.fill(category, timeout=5000)
        with page.expect_response(lambda r: 'search_feed_author' in r.url,
                                  timeout=30000) as ri:
            inp.press('Enter')
        return ri.value
    except Exception as e:
        log(f'[SquareScan] 类目「{category}」搜索失败: {str(e)[:120]}')
        return None


def _square_search_by_name(page, name):
    """按昵称回搜达人（单2 2026-11-23 抖音号回填 dry-run 通路）。

    ⚠️ 交互教训（13:43 现场实证）：搜索框是 aurora **combobox 联想组件**
    （aria-haspopup=listbox）——`fill()` 只设 value、不发完整键盘事件链，
    Enter 后平台**不发** search_feed_author；必须 `press_sequentially` 真人
    逐键输入。联想下拉出现后：有归一化相等的选项⇒点它（页面自己发请求）；
    否则 Enter 直接搜。
    返回 (list, has_more)；失败 → ([], False)。只采集不判定，结果由调用方对拍。"""
    try:
        inp = page.locator('input[placeholder*="主推类目"]').first
        inp.click(timeout=5000)
        # 批跑稳态（14:07 实证）：连搜时输入框可能残留上词选中态/部分值，
        # press_sequentially 是 append ⇒ 词被拼脏 ⇒ 平台 keyword 异常返回默认榜。
        # 输入前确定性清空：全选+退格。
        try:
            inp.press('ControlOrMeta+a', timeout=2000)
            inp.press('Backspace', timeout=2000)
        except Exception:
            pass
        inp.press_sequentially(name, delay=80)
        try:
            page.wait_for_timeout(1200)   # 等联想下拉渲染
            drop = page.locator(
                '[class*="select"] [class*="option"], [role="option"]')
            n_opt = min(drop.count(), 8)
            for i in range(n_opt):
                if _norm_lookup_name(drop.nth(i).inner_text()) == \
                        _norm_lookup_name(name):
                    drop.nth(i).click(timeout=5000)
                    with page.expect_response(
                            lambda r: 'search_feed_author' in r.url,
                            timeout=30000) as ri:
                        pass
                    payload = ri.value.json()
                    _square_assert_not_risk(payload)
                    data = payload.get('data') or {}
                    return data.get('list') or [], bool(data.get('has_more'))
        except Exception:
            pass   # 下拉没出现/没匹配项 ⇒ 回落 Enter 直搜
        with page.expect_response(lambda r: 'search_feed_author' in r.url,
                                  timeout=30000) as ri:
            inp.press('Enter')
        payload = ri.value.json()
        _square_assert_not_risk(payload)
        data = payload.get('data') or {}
        return data.get('list') or [], bool(data.get('has_more'))
    except Exception as e:
        # 诊断留痕：失败时拍现场——区分「没发请求」vs「发了没匹配」vs「响应异常」
        try:
            _dump_page(page, f'lookup_{int(time.time()*1000)}', 'squarelookup')
            log(f'[SquareLookup] 诊断 url={page.url}')
        except Exception:
            pass
        log(f'[SquareLookup] 名字「{name}」搜索失败: {str(e)[:120]}')
        return [], False


def _norm_lookup_name(s):
    """联想选项对拍的昵称归一化（与回填工具 _norm_name 同口径的本地副本——
    worker 控制口不 import 工具层，保持自包含）。"""
    import re as _re
    return _re.sub(r'[\s·•.@#]+', '', str(s or '')).lower()


SQUARE_MAX_PAGES = 5   # ★ 必修①（2026-11-10 验收返工）：翻页找新面孔的上限


def _square_page_signature(lst):
    """一页列表的内容指纹（防翻页拿到重复页时死循环）。只看首条 uid + 条数。"""
    if not lst:
        return 'empty'
    base0 = (lst[0].get('author_base') or {})
    return f'{base0.get("uid") or base0.get("aweme_id") or "?"}:{len(lst)}'


def _square_next_page(page, max_wait=45):
    """滚动达人列表触发下一页 search_feed_author（带 a_bogus 签名的唯一真路：
    签名参数无法手工构造，必须让页面自己发请求）。
    返回 response；没有更多/触发失败 → None。"""
    try:
        page.mouse.move(page.viewport_size['width'] // 2,
                        page.viewport_size['height'] // 2)
        with page.expect_response(lambda r: 'search_feed_author' in r.url,
                                  timeout=max_wait * 1000) as ri:
            # 先滚列表容器（找不到就滚整页），再补一发鼠标滚轮促发
            page.evaluate("""() => {
                const boxes = Array.from(document.querySelectorAll('div')).filter(e =>
                    e.scrollHeight > e.clientHeight + 300 && e.clientHeight > 300);
                if (!boxes.length) { window.scrollTo(0, document.body.scrollHeight); return; }
                boxes.sort((a, b) => a.clientHeight - b.clientHeight);
                boxes[0].scrollTop = boxes[0].scrollHeight;
            }""")
            page.mouse.wheel(0, 1500)
        return ri.value
    except Exception as e:
        log(f'[SquareScan] 翻页未触发新请求: {str(e)[:120]}')
        return None


def _square_collect_new_candidates(page_lists, exists_fn, category, quota,
                                   max_pages=SQUARE_MAX_PAGES):
    """纯函数：跨页收集「库里没有」的新候选（必修① 2026-11-10 验收返工）。

    老大的原话逻辑：对列表先按「抖音号已在库」过滤，本页全是旧的 → 翻下一页，
    直到凑满 quota 或翻满 max_pages 为止——真人商务第二天打开广场会往下翻。

    page_lists: 已抓到的页（list of author list），调用方边翻边 append 后重算。
    exists_fn:  (douyin_id) -> bool  查重函数（注入，便于测试）。
    category:   主推类目过滤；仅当调用方已标 client_side_filter 时才应传入非空。
    返回 {picked, dup_skipped, noid_skipped, pages_used}；
    是否继续翻页由调用方看 len(picked) >= quota 和 has_more 决定（本函数不碰网络）。
    """
    picked, dup_skipped, noid_skipped = [], 0, 0
    seen_ids = set()
    pages_used = 0
    for page_no, cur in enumerate(page_lists[:max_pages]):
        pages_used = page_no + 1
        for a in cur or []:
            f0 = _square_scan_author_to_fields(a)
            did = f0['douyin_id']
            if not did:
                noid_skipped += 1
                continue
            if category and category not in (f0['main_cate'] or []):
                continue
            if did in seen_ids:
                continue                      # 页间去重
            if exists_fn(did):
                dup_skipped += 1
                continue
            seen_ids.add(did)
            picked.append(a)
            if len(picked) >= quota:
                return {'picked': picked, 'dup_skipped': dup_skipped,
                        'noid_skipped': noid_skipped, 'pages_used': pages_used}
    return {'picked': picked, 'dup_skipped': dup_skipped,
            'noid_skipped': noid_skipped, 'pages_used': pages_used}


# ───────────── 广场详情页「小眼睛」取联系方式（主管 2026-11-21 授权） ─────────────
# 只读动作：达人广场 → 搜抖音号 → 点开达人主页 → 点「小眼睛」查看联系方式 → 回填 contact。
# 边界：不联系达人、不谈佣金、不加好友、不发消息；遇风控(10001010A/验证码/滑块)立即停手不重试。
SQUARE_CONTACT_MAX = 5          # 单次任务最多取几个（别长时间占浏览器队列）
SQUARE_CONTACT_GAP = (30, 120)   # 条间真人化节奏（同 square_scan 铁律）


def _square_contact_pick(page):
    """从当前页可见文本里挑联系方式：手机/微信/QQ/邮箱（只认明文，不猜不编）。"""
    try:
        txt = page.inner_text('body')[:40000]
    except Exception:
        txt = ''
    out = {'phone': '', 'wechat': '', 'qq': '', 'email': ''}
    m = re.search(r'(?<!\d)(1[3-9]\d{9})(?!\d)', txt)
    if m:
        out['phone'] = m.group(1)
    m = re.search(r'(?:微信|微信号|VX|V信)\s*[:：]?\s*([A-Za-z][A-Za-z0-9_-]{4,24})', txt, re.I)
    if m:
        out['wechat'] = m.group(1)
    m = re.search(r'(?:QQ)\s*[:：]?\s*([1-9]\d{4,11})', txt)
    if m:
        out['qq'] = m.group(1)
    m = re.search(r'([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})', txt)
    if m:
        out['email'] = m.group(1)
    return out


def _square_click_eye(page):
    """点「小眼睛」查看联系方式。返回 (是否点了, 用的选择器)。"""
    sels = [
        '[class*="eye"]:visible', '[data-testid*="eye"]:visible',
        'svg[class*="eye"]', 'img[src*="eye"]', '[class*="yanjing"]',
        '[title*="联系方式"]', '[aria-label*="联系方式"]',
        'text=查看联系方式', 'text=未看过联系方式',
    ]
    for sel in sels:
        try:
            loc = page.locator(sel)
            n = loc.count()
        except Exception:
            continue
        for i in range(min(n, 4)):
            try:
                el = loc.nth(i)
                if not el.is_visible(timeout=800):
                    continue
                el.click(timeout=3000)
                _human_sleep(1.2, 2.2)
                return True, sel
            except Exception:
                continue
    return False, ''


def _run_square_lookup_impl(row):
    """按名回搜达人拿抖音号（单2 2026-11-23 抖音号回填 dry-run 通路）。

    row = {'id': cid, 'names': [昵称, ...]（≤10）}
    result = {searched: N, per_name: {昵称: {'candidates': [{昵称,抖音号,达人ID,
             粉丝,城市,主推类目}], 'has_more': bool}}}
    ★ 只采集不写库：回填写库由 dry-run 报告经老大拍批量后走工具 --apply
    （自动备份+回读验证，本函数零 DB 写）。真人化节奏：名间 4-8s。
    """
    cid = row['id']
    names = [str(n or '').strip() for n in (row.get('names') or []) if str(n or '').strip()][:10]
    _job_set(cid, status='collecting', stage='检查工作时段', started=time.time())
    if not _square_work_hours_ok():
        err = (f'按名回搜仅在工作时段 {SQUARE_WORK_HOUR_START}:00-'
               f'{SQUARE_WORK_HOUR_END}:00 执行（真人化节奏铁律）')
        log(f'[SquareLookup] {cid} 拒绝：{err}')
        _job_set(cid, status='refused', error=err)
        return
    per_name = {}
    try:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        _job_set(cid, stage='打开达人广场')
        _square_wait_initial_list(page)
        page.wait_for_load_state('domcontentloaded')
        _human_sleep(3, 6)
        _check_login_state(page)
        if _square_risk_dom(page):
            raise SquareRiskBlocked('页面出现验证码/滑块')
        for i, name in enumerate(names):
            _job_set(cid, stage=f'回搜「{name}」（{i+1}/{len(names)}）')
            lst, has_more = _square_search_by_name(page, name)
            cands = []
            for a in lst[:8]:
                f = _square_scan_author_to_fields(a)
                cands.append({'昵称': f['name'], '抖音号': f['douyin_id'],
                              '达人ID': f['douyin_uid'], '粉丝': f['followers'],
                              '城市': f['city'], '主推类目': f['main_cate']})
            per_name[name] = {'candidates': cands, 'has_more': has_more}
            log(f'[SquareLookup] 「{name}」候选 {len(cands)} 条')
            if i < len(names) - 1:
                _human_sleep(4, 8)
        result = {'searched': len(names), 'per_name': per_name}
        _job_set(cid, status='done', stage='完成',
                 result=json.dumps(result, ensure_ascii=False))
        log(f'[SquareLookup] {cid} 完成：{len(names)} 个名字')
    except SquareRiskBlocked as e:
        _job_set(cid, status='risk_blocked', error=str(e),
                 result=json.dumps({'searched': len(per_name),
                                    'per_name': per_name}, ensure_ascii=False))
        log(f'[SquareLookup] {cid} 风控熔断（已有 {len(per_name)} 个名字的结果保留）')
    except Exception as e:
        _job_set(cid, status='error', error=str(e)[:300],
                 result=json.dumps({'searched': len(per_name),
                                    'per_name': per_name}, ensure_ascii=False))
        log(f'[SquareLookup] {cid} 失败: {e}')


def _run_square_contact_impl(row):
    """广场详情页点小眼睛取联系方式（只读取回填 contact）。

    row = {'id': cid, 'items': [{'达人ID', '抖音号', '昵称'}]}
    result = {contacted, available, items:[{抖音号,昵称,contact_available,phone,wechat,qq,email,method,note}]}
    """
    cid = row['id']
    items = (row.get('items') or [])[:SQUARE_CONTACT_MAX]
    _job_set(cid, status='collecting', stage='检查工作时段', started=time.time())
    if not _square_work_hours_ok():
        err = (f'广场取联系方式仅在工作时段 {SQUARE_WORK_HOUR_START}:00-'
               f'{SQUARE_WORK_HOUR_END}:00 执行（真人化节奏铁律）')
        log(f'[SquareContact] {cid} 拒绝：{err}')
        _job_set(cid, status='refused', error=err)
        return
    out_items = []
    try:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        for idx, it in enumerate(items):
            if idx:
                _human_sleep(*SQUARE_CONTACT_GAP)
            did = str(it.get('抖音号') or it.get('douyin_id') or '').strip()
            name = str(it.get('昵称') or it.get('name') or '').strip()
            rec = {'达人ID': it.get('达人ID') or '', '抖音号': did, '昵称': name,
                   'contact_available': False, 'phone': '', 'wechat': '',
                   'qq': '', 'email': '', 'method': '', 'note': ''}
            try:
                if _square_risk_dom(page):
                    raise SquareRiskBlocked('页面出现验证码/滑块')
                profile, _picked = _search_and_open(page, name, did, cid)
                if _square_risk_dom(profile):
                    raise SquareRiskBlocked('达人主页出现验证码/滑块')
                clicked, sel = _square_click_eye(profile)
                rec['method'] = ('小眼睛已点:' + sel) if clicked else '未找到小眼睛入口'
                got = _square_contact_pick(profile)
                for k, v in got.items():
                    if v:
                        rec[k] = v
                rec['contact_available'] = any(got.values())
                rec['note'] = ('已从达人主页明文回填' if rec['contact_available']
                               else '点过小眼睛但页面无明文联系方式（平台侧可能未开放/需权限）')
                try:
                    profile.close()
                except Exception:
                    pass
            except SquareRiskBlocked:
                raise
            except Exception as e:
                rec['note'] = f'取联系方式失败：{e}'
            out_items.append(rec)
            log(f'[SquareContact] {cid} {did} {name} → available={rec["contact_available"]} '
                f'phone={bool(rec["phone"])} wechat={bool(rec["wechat"])}')
        _job_set(cid, status='done', stage='完成', result=json.dumps(
            {'contacted': len(out_items),
             'available': sum(1 for r in out_items if r['contact_available']),
             'items': out_items}, ensure_ascii=False))
    except SquareRiskBlocked as e:
        log(f'[SquareContact] {cid} 风控拦截，停止不重试：{e}')
        _job_set(cid, status='blocked_risk', error=str(e))
    except Exception as e:
        log(f'[SquareContact] {cid} 失败：{e}')
        _job_set(cid, status='failed', error=str(e))


def _run_square_scan_impl(row):
    """达人广场扫描（团长端有头浏览器串行队列，与其它任务互斥共用）。

    契约：square_scan(category, quota=5) → 达人原始数据列表
    row = {'id', 'category': 主推类目名（空=全部）, 'quota': int}
    result = {category, quota, scanned, inserted, duplicates, skipped, source, items}
    items[] = {达人ID, 抖音号, 昵称, 粉丝指数, 30天结算额, 联系方式可得性, 主推类目, 入库}
    """
    cid = row['id']
    category = (row.get('category') or '').strip()
    quota = _square_quota(row.get('quota'))
    _job_set(cid, status='collecting', stage='检查工作时段', started=time.time())
    if not _square_work_hours_ok():
        err = (f'达人广场扫描仅在工作时段 {SQUARE_WORK_HOUR_START}:00-'
               f'{SQUARE_WORK_HOUR_END}:00 执行（真人化节奏铁律）')
        log(f'[SquareScan] {cid} 拒绝：{err}')
        _job_set(cid, status='refused', error=err)
        return
    log(f'[SquareScan] {cid} 开始：category={category or "全部"} quota={quota}')
    try:
        page = _switch_to(BROWSER, DAREN_BROWSER)
        _job_set(cid, stage='打开达人广场')
        resp = _square_wait_initial_list(page)
        page.wait_for_load_state('domcontentloaded')
        _human_sleep(4, 7)
        _check_login_state(page)
        if _square_risk_dom(page):
            raise SquareRiskBlocked('页面出现验证码/滑块')

        _job_set(cid, stage='解析列表')
        payload = resp.json()
        _square_assert_not_risk(payload)
        data1 = payload.get('data') or {}
        authors = data1.get('list') or []
        has_more = bool(data1.get('has_more'))
        client_side_filter = False

        if category:
            _job_set(cid, stage=f'搜索类目「{category}」')
            _human_sleep(2, 4)
            resp2 = _square_select_category(page, category)
            if resp2 is not None:
                payload2 = resp2.json()
                _square_assert_not_risk(payload2)
                data2 = payload2.get('data') or {}
                lst2 = data2.get('list') or []
                if lst2:
                    authors = lst2
                    has_more = bool(data2.get('has_more'))
                    # 搜索是相关度排序（会命中昵称含类目的达人）⇒ 有 main_cate 命中的
                    # 优先精选（数据平台给的，不是编造）；精选有命中则后续收集按 main_cate 过滤
                    picked_cat = _square_pick_by_category(authors, category, quota)
                    if picked_cat:
                        authors, client_side_filter = picked_cat, True
                    _job_set(cid, stage=f'已搜「{category}」，本页 {len(lst2)} 条，'
                                        f'main_cate 命中 {len(picked_cat)} 条')
                else:
                    log(f'[SquareScan] {cid} 类目搜索为空，客户端 main_cate 筛选')
                    picked0 = _square_pick_by_category(authors, category, quota)
                    if picked0:
                        authors, client_side_filter = picked0, True
            else:
                log(f'[SquareScan] {cid} 类目「{category}」搜索失败，客户端 main_cate 筛选兜底')
                picked0 = _square_pick_by_category(authors, category, quota)
                if picked0:
                    authors, client_side_filter = picked0, True

        # ── 必修①（2026-11-10 验收返工）：先滤「已在库」，凑不满就翻页找新面孔 ──
        # 老大验收原话：每天从相关度排序第一页开头取 ⇒ 永远「重复 5」；
        # 修法 = 先按抖音号滤掉库里的，本页全旧 → 翻下一页（真人商务会往下翻）。
        cat_filter = category if client_side_filter else ''
        page_lists = [authors]
        sigs = {_square_page_signature(authors)}
        coll = _square_collect_new_candidates(page_lists, _square_talent_exists,
                                              cat_filter, quota)
        while (len(coll['picked']) < quota and has_more
               and len(page_lists) < SQUARE_MAX_PAGES):
            _job_set(cid, stage=f'翻第 {len(page_lists) + 1} 页找新面孔'
                              f'（已滤已在库 {coll["dup_skipped"]} 个）')
            _human_sleep(2, 4)
            resp_n = _square_next_page(page)
            if resp_n is None:
                break
            payload_n = resp_n.json()
            _square_assert_not_risk(payload_n)
            data_n = payload_n.get('data') or {}
            nxt = data_n.get('list') or []
            has_more = bool(data_n.get('has_more'))
            if not nxt or _square_page_signature(nxt) in sigs:
                break                       # 没有新内容（防 SPA 重发同页死循环）
            sigs.add(_square_page_signature(nxt))
            page_lists.append(nxt)
            coll = _square_collect_new_candidates(page_lists, _square_talent_exists,
                                                  cat_filter, quota)
        picked = coll['picked']
        pre_dups, pre_noid, pages_used = coll['dup_skipped'], coll['noid_skipped'], coll['pages_used']
        log(f'[SquareScan] {cid} 候选收集：{pages_used} 页 / 新候选 {len(picked)}'
            f' / 已在库滤掉 {pre_dups} / 无抖音号 {pre_noid} / has_more={has_more}')

        source = 'square_scan_' + datetime.now().strftime('%Y%m%d')
        decide = bool(row.get('decide'))
        items, inserted, dups, skipped = [], 0, 0, 0
        if decide:
            # 修订2 员工驱动模式：只收集候选、不入库（无条间真人睡眠——没逐个点详情）。
            # 入库/排除由小拓 agent 逐个判定后调 /square-decide（手是手、脑是脑）。
            _job_set(cid, stage='候选待判定')
            for a in picked:
                f = _square_scan_author_to_fields(a)
                items.append({
                    '达人ID': f['douyin_uid'] or str(
                        (a.get('author_base') or {}).get('author_id') or ''),
                    '抖音号': f['douyin_id'],
                    '昵称': f['name'],
                    '粉丝指数': f['followers'],
                    '30天结算额': [f['settle_d30_low'], f['settle_d30_high']],
                    '联系方式可得性': '有' if f['contact_available'] else '未披露',
                    '主推类目': f['main_cate'],
                    '达人等级': f['level'],
                    '城市': f['city'],
                })
        else:
            _job_set(cid, stage='逐条查重入库')
            for i, a in enumerate(picked):
                f = _square_scan_author_to_fields(a)
                item = {
                    '达人ID': f['douyin_uid'] or str(
                        (a.get('author_base') or {}).get('author_id') or ''),
                    '抖音号': f['douyin_id'],
                    '昵称': f['name'],
                    '粉丝指数': f['followers'],
                    '30天结算额': [f['settle_d30_low'], f['settle_d30_high']],
                    '联系方式可得性': '有' if f['contact_available'] else '未披露',
                    '主推类目': f['main_cate'],
                }
                if not f['douyin_id']:
                    skipped += 1
                    item['入库'] = 'skipped（平台未给抖音号，缺一不入库）'
                elif _square_talent_exists(f['douyin_id']):
                    dups += 1               # 翻页窗口内被别并发入过库（竞态守卫，正常极少触发）
                    item['入库'] = 'duplicate（达人库已存在）'
                else:
                    tid = _square_insert_talent(f, source)
                    inserted += 1
                    item['入库'] = f'inserted（{tid}）'
                items.append(item)
                if i < len(picked) - 1:
                    _human_sleep(30, 120)   # ★ 真人化节奏：条间 30-120s 随机

        result = {'category': category or '全部', 'quota': quota,
                  'mode': 'decide' if decide else 'auto',
                  'scanned': len(picked), 'inserted': inserted,
                  'duplicates': pre_dups + dups, 'skipped': pre_noid + skipped,
                  'pages_used': pages_used, 'has_more': has_more,
                  'source': source,
                  'client_side_filter': client_side_filter, 'items': items}
        _job_set(cid, status='done', stage='完成',
                 result=json.dumps(result, ensure_ascii=False))
        _square_anchor_save(cid)   # §191 跨重启桥：report 可能在重启后的新进程里落库
        log(f'[SquareScan] {cid} 完成：翻{pages_used}页 / 深看 {result["scanned"]} '
            f'/ 新入库 {inserted} / 已在库滤掉 {pre_dups + dups} / 无抖音号 {pre_noid + skipped}')
    except SquareRiskBlocked as e:
        err = f'达人广场风控拦截：{e}（铁律：立即停手，绝不重试）'
        log(f'[SquareScan] {cid} ★ 风控停手：{err}')
        try:
            if BROWSER.page:
                _dump_page(BROWSER.page, 'square_risk', cid)
        except Exception:
            pass
        _square_notify_admin(
            '达人广场风控告警',
            f'square_scan {cid} 触发风控（{e}），已立即停手。请勿重试，'
            f'等待环境冷却并人工检查。时间 {datetime.now():%Y-%m-%d %H:%M}')
        _job_set(cid, status='blocked_risk', error=err)
    except NeedLogin as e:
        err = f'团长端登录态缺失: {e}'
        log(f'[SquareScan] {cid} {err}')
        _job_set(cid, status='need_login', error=err)
    except BrowserLoopPoisoned:
        raise
    except Exception as e:
        err = f'{type(e).__name__}: {e}'
        log(f'[SquareScan] {cid} 失败: {err}\n{traceback.format_exc()[:1200]}')
        try:
            if BROWSER.page:
                _dump_page(BROWSER.page, 'fatal', cid)
        except Exception:
            pass
        _job_set(cid, status='failed', error=err)


# ───────────────── 达人端商品接口（商品ID → 结构化商品数据） ─────────────────
# ★ 2026-10-21 浏览器上下文实测定位（不是文档推测）：
#   POST https://buyin.jinritemai.com/pc/selection/common/material_list
#   body: {"scene":"PCSquareSearch","size":N,"search_text":"<商品ID>","cursor":0,
#          "extra":{...},"filters":{}}
#   → data.summary_promotions[] 里就是结构化商品数据
#     （名称/主图/三级类目/月销/好评率/近30天销量曲线/佣金费率/到手价/店铺体验分）
#
# ★★ 踩坑记录：scene 必须用 PCSquareSearch（搜索场景）。
#    用 PCSquareFeed（信息流场景）时 search_text 会被**静默忽略**，
#    返回全量商品流（total=2998），根本不是你要的那个商品 —— 不报错，最坑。
DAREN_PRODUCT_PATH = '/pc/selection/common/material_list'
# ★ 用**绝对 URL**：相对路径会按当前页面 origin 解析 —— 页面若停在
#   haohuo/douyinec 域，相对路径就打到了错误的域（实测 404）。
DAREN_PRODUCT_FULL = 'https://buyin.jinritemai.com/pc/selection/common/material_list'
DAREN_PRODUCT_EXTRA = {
    'new_session_strategy': '1', 'search_id': '', 'session_id': '',
    'use_kol_product': '1', 'trigger_ids': '', 'feed_source': '',
    'share_return_scene': '',
}
# ═══════════════════════════════════════════════════════════════════════
# 通用达人端接口采集（2026-10-24 新增）
#
# 为什么要做这个（老大给了抖音达人AI助手的商品推荐截图，要求对齐）：
#   达人端推荐理由用了 9 个维度，其中「转化率」「榜单排名」「推荐指数」
#   在 material_list 里**取不到**（该接口只有价格/佣金/销量/店铺分/好评率/类目…）。
#   需要探别的达人端接口（/pc/diagnose/get_total 商品诊断、
#   /pc/selection_tool/promotion/list 选品工具…），而每次探都改一次 worker 太浪费。
#
# ★ 原理：与 _run_daren_product_impl 同构 —— 在**达人端页面内** fetch，
#   a_bogus 签名由页面自己带，我们只管发请求（页面外的裸 fetch 会被风控）。
# ★ 与 material_list 同款坑：新会话冷启动第一次调用会**返回空列表而不是报错**
#   → 空结果要当「可能没就绪」重试，不能当「资源不存在」。
# ★ 安全：只允许 **buyin.jinritemai.com** 域下的路径（防 SSRF / 防打到别的域）。
# ═══════════════════════════════════════════════════════════════════════
DAREN_API_BASE = 'https://buyin.jinritemai.com'
DAREN_API_ALLOWED_PREFIX = ('/pc/', '/mpa/')
# 允许的通用接口白名单（防止被当成任意代理用）
DAREN_API_ALLOWED = (
    '/pc/diagnose/get_total',
    '/pc/selection_tool/promotion/list',
    '/pc/selection_tool/promotion/pools',
    '/pc/decision/comment/list',
    # 联盟榜单（2026-10-24 定位）：榜单排名 + 近N日销量（可按体裁筛短视频）
    #   POST board_pmt body={rank_type,date_type,genre_type,cate_id,cate_level,cursor,count}
    #   date_type: realtime/1d/7d/30d；genre_type: all/video/live/window/artc
    #   rank_type: sale(爆款榜)/trend(趋势榜)/seller(带货榜)/sales(常销榜)
    '/pc/leaderboard_26/board_pmt',
    '/pc/leaderboard_26/get_board_default_info',
    '/pc/selection_square/get_filter',
    # 商品决策页「带货内容」模块（2026-11-07 扫码实测钉死，闭环二期
    #   「前几位带货达人」数据源）。POST，body 契约见
    #   daren_cockpit/tools/product_talent_stats.py 模块 docstring：
    #   biz_id=promotion_id + data_module=dynamic + param_type=12
    #   → data.model.sale_content_data.content_list[]（达人昵称/粉丝/
    #   销量·GMV 区间文案/share_url 里的平台达人 id）
    '/pc/selection/decision/pack_detail',
    # 菜单/权限（拿「联盟榜单 / 选品AI助手 / 热点趋势」等子页真实路径用）
    '/api/permission/menu',
    '/api/permission/menu/match',
)
# 达人端会话失效时，等老大扫码的最长秒数（登录是人工动作，系统只负责等）
DAREN_LOGIN_WAIT = 300


def _dnum(node, default=None):
    """从接口的 {origin, integer, decimal, suffix} 结构里取数值。"""
    if node is None:
        return default
    if isinstance(node, (int, float)):
        return node
    if isinstance(node, dict):
        for k in ('origin', 'integer'):
            v = node.get(k)
            if v not in (None, ''):
                try:
                    return float(v)
                except Exception:
                    pass
    return default


def _dmoney(node, prefix='¥'):
    """金额：接口给的是**分**（origin=890 → 8.9 元）。"""
    v = _dnum(node)
    if v is None:
        return ''
    s = f'{v / 100.0:.2f}'.rstrip('0').rstrip('.')
    return f'{prefix}{s}'


def _parse_daren_product(item):
    """达人端接口的一条商品 → 统一商品字段（与旧 LLM 链路同一套 key，前端不用改）。"""
    bm = item.get('base_model') or {}
    pi = bm.get('product_info') or {}
    promo = bm.get('promotion_info') or {}
    mk = bm.get('marketing_info') or {}
    shop = bm.get('shop_info') or {}
    cat = pi.get('category') or {}

    def cname(lv):
        return (cat.get(lv) or {}).get('category_name') or ''

    def cid(lv):
        return str((cat.get(lv) or {}).get('category_id') or '')

    cos = ((promo.get('cos_info') or {}).get('cos') or {})
    ad_cos = ((promo.get('cos_info') or {}).get('ad_cos') or {})
    price_node = (mk.get('price_desc') or {}).get('price')
    ratio = _dnum(cos.get('cos_ratio'))
    ad_ratio = _dnum(ad_cos.get('cos_ratio'))
    good = _dnum(pi.get('good_ratio'))
    sale = _dnum(pi.get('month_sale'))
    authors = _dnum(promo.get('cooper_author_num'))
    # 店铺体验分是嵌套的 {"shop_score_info": {"shop_score": {"score": 81}}}，
    # _dnum 认不出这层 → 直接取 score
    _ss = (shop.get('shop_score_info') or {}).get('shop_score')
    score = _ss.get('score') if isinstance(_ss, dict) else _dnum(_ss)

    tags = []
    for t in ((bm.get('tag_info') or {}).get('second_tags') or []):
        tx = ((t.get('text') or {}).get('text')) or ''
        if tx:
            tags.append(tx)
    sale_axis = []
    for p in (pi.get('sale_axis') or []):
        if isinstance(p, dict):
            sale_axis.append({'date': p.get('x'), 'qty': p.get('y')})
    img = ''
    try:
        u = (pi.get('main_img') or {}).get('url_list') or []
        img = u[0] if u else ''
    except Exception:
        pass

    # ★ 榜单推荐理由（2026-10-24 定位）：平台**只在商品上榜时**才给这段，
    #   形如「露趾凉鞋橱窗带货常销榜·第5名」，extra 里带完整榜单元数据
    #   (rank / rank_type / date_type / genre_type / leaderboard_name)。
    #   ⇒ 这是「榜单排名」的**平台真值**，且覆盖榜外商品（我们自己的抓榜抓不到）。
    _rr = (((item.get('custom_model') or {}).get('selection_square_model') or {})
           .get('recommend_reason') or {})
    _rr = _rr.get('recommend_reason') or {}
    board = {}
    if isinstance(_rr, dict):
        ex = _rr.get('extra') or {}
        board = {
            'rank': ex.get('rank') or ex.get('cur_rank') or '',
            'rank_type': ex.get('rank_type') or '',
            'date_type': ex.get('date_type') or '',
            'genre_type': ex.get('genre_type') or '',
            'leaderboard_name': ex.get('leaderboard_name') or '',
            'industry_id': ex.get('industry_id') or '',
            'rank_id': ex.get('rank_id') or '',
        }

    return {
        'product_id': str(item.get('product_id') or ''),
        'promotion_id': str(item.get('promotion_id') or ''),
        'name': pi.get('name') or '',
        'price': _dmoney(price_node),
        'commission': _dmoney(cos.get('cos_fee')),
        'commission_rate': (f'{ratio:g}%' if ratio is not None else ''),
        # 广告佣金（投千川）单列 —— 达人端同时看得到自然佣金和广告佣金
        'ad_commission_rate': (f'{ad_ratio:g}%' if ad_ratio is not None else ''),
        'commission_label': (promo.get('cos_info') or {}).get('cos_ratio_text') or '',
        'sales': (str(int(sale)) if sale is not None else ''),
        'shop': shop.get('shop_name') or '',
        # ★ category 给**一级类目**：达人侧的「带货类目分布」用的就是平台一级类目
        #   （服饰内衣/美妆/居家日用…），商品侧必须同层才可比。
        #   二三级另存字段，需要时再取。
        'category': cname('first_category') or cname('second_category'),
        'category_first': cname('first_category'),
        'category_second': cname('second_category'),
        'category_third': cname('third_category'),
        'category_first_id': cid('first_category'),
        'category_second_id': cid('second_category'),
        'category_third_id': cid('third_category'),
        'shop_score': (str(int(score)) if score is not None else ''),
        'main_img': img,
        'resolved_url': pi.get('detail_url') or '',
        'good_ratio': (f'{good:.1f}%' if good is not None else ''),
        'cooper_author_num': (str(int(authors)) if authors is not None else ''),
        'sale_axis': sale_axis,
        'tags': tags,
        'coupon': ('消费券' if '消费券' in tags else ''),
        'recommend_reason': (_rr.get('text') or ''),
        'board': board,
        'highlights': '',
        'target_crowd': '',
        'source': '平台商品接口',
    }


def _ensure_buyin_page(page):
    """把达人端浏览器停在 buyin 域（SSO 会自动跳转），返回最终 URL。

    ★ 必须在 buyin 域内才能 fetch 接口（跨域被 CORS 拦）。
    ★ 为什么要「等 URL 稳定」：从官网/商品页跳工作台会连跳好几跳
      （mpa/account/login → sso → dashboard），跳转期间执行 evaluate
      会抛 "Execution context was destroyed" —— 等 URL 连续两次不变再干活。
    """
    if 'buyin.jinritemai.com' not in (page.url or ''):
        try:
            page.goto('https://buyin.jinritemai.com/dashboard/merch-picking-library',
                      timeout=60000)
        except Exception as e:
            log(f'[Browser] 跳转达人工作台失败: {e}')
    last, stable = None, 0
    for _ in range(12):
        try:
            page.wait_for_load_state('domcontentloaded', timeout=15000)
        except Exception:
            pass
        u = page.url or ''
        if u == last:
            stable += 1
            if stable >= 2:
                break
        else:
            last = u
            stable = 0
        time.sleep(1)
    return page.url or ''


DAREN_SSO_ENTRY = ('https://buyin.jinritemai.com/mpa/account/login'
                    '?log_out=1&type=24')   # 官网导航里的「达人工作台」入口（走完整 SSO 换 session）


# ⚠️ 2026-10-21 删除 `_daren_sso_relogin()`：
#   它用带 `log_out=1` 的 URL 自动「重登」，而那是**登出**语义 ——
#   反复走它会让服务端把已有会话标为失效（实测：cookie 还在本地，
#   但 SSO `check_login` 返回 `subject_has_login:false`，接口全线
#   `code=-2 用户未登录`）。登录是**人工动作**（扫码），
#   系统只负责：引导 → 检测 → 等待 → 继续（见 `_prompt_daren_login` /
#   `_enter_daren_workspace`）。别再加回来。


def _prompt_daren_login(page):
    """把浏览器停到**扫码页**，等老大扫码。

    ★★★ 铁律：绝对不要 goto 带 `log_out=1` 的 URL ★★★
      那是**登出**语义 —— 反复走它会让服务端把已有会话标为失效
      （实测踩过：cookie 还在本地，但 `check_login` 返回
      `subject_has_login:false`，接口全线 `code=-2 用户未登录`）。
      登录是**人工动作**（扫码），系统只负责：引导 → 检测 → 等待 → 继续。

    路径按老大实测走通的来：官网首页 → 「登录」→「达人工作台」→ 停在扫码页。
    """
    try:
        # 已经在扫码页就别动它 —— 重新导航会刷新二维码，老大扫的码就失效了
        if 'mpa/account/login' in (page.url or ''):
            log(f'[DarenProduct] 已在扫码页，保持不动 url={page.url}')
            return
        page.goto(DAREN_HOME, timeout=60000)
        page.wait_for_load_state('domcontentloaded')
        time.sleep(2)
        # 已登录（官网首页出现「达人工作台」入口）→ 直接进，别点「登录」
        try:
            hrefs = page.evaluate(
                "() => Array.from(document.querySelectorAll('a'))"
                ".map(a => (a.textContent||'').trim() + '|' + (a.getAttribute('href')||''))"
                ".filter(x => x.includes('|') && x.split('|')[1])")
        except Exception:
            hrefs = []
        for h in hrefs:
            txt, href = h.split('|', 1)
            if '达人工作台' in txt and '机构' not in txt:
                if href.startswith('//'):
                    href = 'https:' + href
                elif href.startswith('/'):
                    href = 'https://www.douyinec.com' + href
                page.goto(href.replace('log_out=1', ''), timeout=60000)
                page.wait_for_load_state('domcontentloaded')
                time.sleep(2)
                log(f'[DarenProduct] 已登录，直接进达人工作台 url={page.url}')
                return
        # 未登录 → 点「登录」→「达人工作台」，停在扫码页
        try:
            page.locator('text=登录').first.click(timeout=8000)
            time.sleep(2)
            page.locator('text=达人工作台').first.click(timeout=8000)
            time.sleep(3)
            log(f'[DarenProduct] 已打开扫码页 url={page.url}')
        except Exception as e:
            log(f'[DarenProduct] 点登录入口失败（需人工扫码）: {e}')
    except Exception as e:
        log(f'[DarenProduct] 打开登录页失败: {e}')


def _enter_daren_workspace(page):
    """扫码后从官网进「达人工作台」—— **状态驱动，不定时导航**。

    ★★★ 为什么必须状态驱动 ★★★
      等待老大扫码期间，如果定时把页面导航走，就会**打断他正在扫的码**
      （扫码页被跳走 = 白扫）。所以：
        - 页面还在官网首页且**没有**「达人工作台」入口 → 说明还没登录 → **什么都别动**
        - 官网首页出现「达人工作台」入口 → 说明扫码已完成 → 这时才跳进去
    ★ 跳的时候去掉 `log_out` 参数（那是登出语义，会注销自己的会话）。
    """
    if 'buyin.jinritemai.com' in (page.url or ''):
        return page.url or ''
    try:
        hrefs = page.evaluate(
            "() => Array.from(document.querySelectorAll('a'))"
            ".map(a => (a.textContent||'').trim() + '|' + (a.getAttribute('href')||''))"
            ".filter(x => x.includes('|') && x.split('|')[1])")
    except Exception as e:
        log(f'[DarenProduct] 读导航链接失败: {e}')
        return page.url or ''
    for h in hrefs:
        txt, href = h.split('|', 1)
        if '达人工作台' in txt and '机构' not in txt:
            if href.startswith('//'):
                href = 'https:' + href
            elif href.startswith('/'):
                href = 'https://www.douyinec.com' + href
            # ★ 去掉 log_out：进工作台不需要登出语义
            href = href.replace('log_out=1', '')
            try:
                page.goto(href, timeout=60000)
                page.wait_for_load_state('domcontentloaded')
                time.sleep(3)
                log(f'[DarenProduct] 已进达人工作台 url={page.url}')
            except Exception as e:
                log(f'[DarenProduct] 进入达人工作台失败: {e}')
            return page.url or ''
    # 还没登录（页面上只有「登录」按钮）→ 保持现状，等老大扫码
    return page.url or ''


def _run_daren_api_impl(row):
    """通用达人端接口采集：在达人端页面内 fetch（签名天然具备）→ 原样返回 JSON。

    入参 row: {id, path, method='GET'|'POST', body={}, query={}}
    出参 job.result: JSON 字符串（接口原始响应，便于调用方自己看字段）

    ★ 与 _run_daren_product_impl 同款坑：会话未就绪时接口**返回空列表而不报错**
      → 空结果当「可能没就绪」重试，最多 3 次。
    ★ 白名单：只允许 DAREN_API_ALLOWED 里的路径 ⇒ 不会被当成任意代理。
    """
    cid = row['id']
    path = str(row.get('path') or '').strip()
    method = str(row.get('method') or 'GET').upper()
    body = row.get('body') or {}
    query = row.get('query') or {}

    if path not in DAREN_API_ALLOWED:
        raise ValueError(f'path 不在白名单: {path}')
    if method not in ('GET', 'POST'):
        raise ValueError(f'method 不支持: {method}')

    _job_set(cid, status='collecting', stage='启动达人端浏览器', started=time.time())
    log(f'[DarenAPI] {cid} {method} {path}')
    try:
        page = _switch_to(DAREN_BROWSER, BROWSER)
        full_url = DAREN_API_BASE + path
        if query:
            from urllib.parse import urlencode
            full_url += '?' + urlencode(query)

        err = ''
        attempt = 0
        code = None
        payload = None
        login_prompted = False
        login_deadline = time.time() + DAREN_LOGIN_WAIT
        while True:
            attempt += 1
            _ensure_buyin_page(page)
            if 'buyin.jinritemai.com' not in (page.url or ''):
                if not login_prompted:
                    login_prompted = True
                    log(f'[DarenAPI] {cid} 未进达人工作台（{page.url}），已打开登录页，请扫码')
                    _prompt_daren_login(page)
                if time.time() > login_deadline:
                    raise NeedLogin('请在弹出的浏览器里扫码登录达人工作台')
                time.sleep(15)
                _enter_daren_workspace(page)
                continue
            try:
                out = page.evaluate("""async (args) => {
                    try {
                        const opt = {method: args.method, credentials: 'include',
                                     headers: {'Content-Type': 'application/json'}};
                        if (args.method !== 'GET') opt.body = JSON.stringify(args.body || {});
                        const r = await fetch(args.url, opt);
                        return {status: r.status, text: (await r.text()).slice(0, 2000000)};
                    } catch (e) { return {error: String(e)}; }
                }""", {'url': full_url, 'method': method, 'body': body})
            except Exception as e:
                out = {'error': f'页面执行失败(可能正在跳转): {e}'}

            if not isinstance(out, dict) or out.get('error'):
                err = f"接口调用失败: {(out or {}).get('error')}"
            elif out.get('status') != 200:
                err = f'接口返回 HTTP {out.get("status")}'
            else:
                try:
                    payload = json.loads(out.get('text') or '{}')
                except Exception as e:
                    err = f'接口返回不是 JSON: {e}'
                    payload = None
                code = (payload or {}).get('code')
                if code in (0, '0'):
                    # 成功；但可能返回空 data（会话未就绪）⇒ 也当未就绪重试
                    if (payload or {}).get('data'):
                        break
                    err = '接口返回空 data（会话可能未就绪）'
                elif code == -2:
                    err = '会话失效(code=-2 用户未登录)'
                    if not login_prompted:
                        login_prompted = True
                        log(f'[DarenAPI] {cid} {err}，已打开登录页，请扫码')
                        _prompt_daren_login(page)
                    if time.time() > login_deadline:
                        raise NeedLogin('达人端会话已失效，请在弹出的浏览器里扫码重登')
                    time.sleep(15)
                    _enter_daren_workspace(page)
                    continue
                else:
                    err = (f'接口返回 code={code} '
                           f'msg={(payload or {}).get("msg") or (payload or {}).get("message") or ""}')
                    # ★ 非 0 且非 -2 的 code（如风控码 11001）是**失败**，不是成功
                    #   ⇒ payload 置空，让循环外的 payload is None 分支抛错
                    payload = None
            if attempt >= 3:
                break
            log(f'[DarenAPI] {cid} 第{attempt}次未拿到数据({err})，刷新会话后重试')
            try:
                page.reload(timeout=60000)
            except Exception as e:
                log(f'[DarenAPI] {cid} 刷新页面失败: {e}')
            _ensure_buyin_page(page)

        if payload is None:
            raise RuntimeError(f'接口采集失败：{err or "未知"}')
        _job_set(cid, status='done', stage='完成',
                 result=json.dumps(payload, ensure_ascii=False))
        log(f'[DarenAPI] {cid} 完成 code={code} url={full_url}')
    except NeedLogin as e:
        _job_set(cid, status='failed', stage='需要登录', error=str(e))
    except ProductNotFound as e:
        _job_set(cid, status='not_found', stage='未找到', error=str(e))
    except Exception as e:
        _job_set(cid, status='failed', stage='异常', error=f'{type(e).__name__}: {e}')


def _run_daren_product_impl(row):
    """商品ID → 达人端选品广场接口 → 结构化商品数据。

    ★ 完全不走 LLM：接口直接给结构化字段（价格/佣金/月销/好评率/类目/店铺分…），
      比「打开商品页再让 AI 读正文」准得多也快得多 ——
      实测商品页正文里**根本没有商品数据**（389KB 壳页，product_id 出现 0 次）。
    """
    cid = row['id']
    pid = str(row.get('product_id') or '').strip()
    _job_set(cid, status='collecting', stage='启动达人端浏览器', started=time.time())
    log(f'[DarenProduct] {cid} 开始查商品: {pid}')
    try:
        page = _switch_to(DAREN_BROWSER, BROWSER)
        _job_set(cid, stage='查询平台商品接口')
        body = {
            'scene': 'PCSquareSearch',
            'size': int(row.get('size') or 5),
            'search_text': pid,
            'cursor': 0,
            'extra': dict(DAREN_PRODUCT_EXTRA),
            'filters': {},
        }
        # ★ 为什么要重试：接口 URL 上带 msToken + **a_bogus**（抖音请求签名），
        #   我们在页面内自己 fetch 拼不出 a_bogus → 新会话冷启动时服务端
        #   **不报错、直接返回空列表**（实测：新启动浏览器的第一次调用就空，
        #   第二次起就正常）。所以「空」要当成「可能没就绪」重试，
        #   而不是当成「商品不存在」直接报错。
        items, err = [], ''
        attempt = 0
        code = None
        login_prompted = False
        login_deadline = time.time() + DAREN_LOGIN_WAIT
        while True:
            attempt += 1
            # ① 必须在 buyin 域内才能 fetch（跨域 CORS 拦）。
            #    没落域 = 会话没建立 → 走引导扫码流程，不猜「商品不存在」。
            _ensure_buyin_page(page)
            if 'buyin.jinritemai.com' not in (page.url or ''):
                if not login_prompted:
                    login_prompted = True
                    log(f'[DarenProduct] {cid} 未进达人工作台（{page.url}），'
                        f'已打开登录页，请扫码')
                    _prompt_daren_login(page)
                if time.time() > login_deadline:
                    raise NeedLogin('请在弹出的浏览器里扫码登录达人工作台')
                time.sleep(15)
                _enter_daren_workspace(page)
                continue
            try:
                out = page.evaluate("""async (args) => {
                    try {
                        const r = await fetch(args.path, {
                            method: 'POST', credentials: 'include',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify(args.body)});
                        return {status: r.status, text: (await r.text()).slice(0, 200000)};
                    } catch (e) { return {error: String(e)}; }
                }""", {'path': DAREN_PRODUCT_FULL, 'body': body})
            except Exception as e:
                # 「Execution context was destroyed」= 执行期间页面在跳转 → 当作一次失败重试
                out = {'error': f'页面执行失败(可能正在跳转): {e}'}
            if not isinstance(out, dict) or out.get('error'):
                err = f'接口调用失败: {(out or {}).get("error")}'
            elif out.get('status') != 200:
                err = f'接口返回 HTTP {out.get("status")}'
            else:
                try:
                    data = json.loads(out.get('text') or '{}')
                except Exception as e:
                    err = f'接口返回不是 JSON: {e}'
                    data = {}
                code = data.get('code')
                if code in (0, '0'):
                    items = ((data.get('data') or {}).get('summary_promotions')) or []
                    if items:
                        break
                    err = '接口返回空列表（会话可能未就绪）'
                elif code == -2:
                    # ★ code=-2「用户未登录」= **会话失效**，不是「商品不存在」。
                    #   ★★ 绝不自动登出重登：带 log_out=1 的 URL 是**登出**语义，
                    #      反复走它会让服务端把会话标为失效（实测踩过：
                    #      cookie 还在本地，但 check_login 返回 subject_has_login:false）。
                    #   正确做法：登录是**人工动作** → 引导老大扫码 → 轮询等待 → 自动续跑。
                    err = '会话失效(code=-2 用户未登录)'
                    if not login_prompted:
                        login_prompted = True
                        log(f'[DarenProduct] {cid} {err}，已打开登录页，请扫码')
                        _prompt_daren_login(page)
                    if time.time() > login_deadline:
                        raise NeedLogin('达人端会话已失效，请在弹出的浏览器里扫码重登')
                    time.sleep(15)
                    _enter_daren_workspace(page)   # 扫码后进工作台，再试
                    continue
                else:
                    err = (f'接口返回 code={code} '
                           f'msg={data.get("msg") or data.get("message") or ""}')
            if attempt >= 3:
                break
            log(f'[DarenProduct] {cid} 第{attempt}次未拿到数据({err})，刷新会话后重试')
            try:
                page.reload(timeout=60000)
            except Exception as e:
                log(f'[DarenProduct] {cid} 刷新页面失败: {e}')
            # _ensure_buyin_page 内部会等 URL 连续两次不变（SSO 跳完再动手）
            _ensure_buyin_page(page)
        if not items:
            # ★ 单独用 not_found 状态：这是「平台确实没有这个商品的数据」
            #   （已下架 / 不在选品广场推广池），不是技术故障 ——
            #   重试、换链路都没用，调用方要据此直接指路到「发商品截图」。
            raise ProductNotFound(
                f'平台查不到这个商品（可能已下架，或不在当前推广池）'
                f'；已重试 3 次，最后一次原因: {err or "未知"}')
        fields = _parse_daren_product(items[0])
        fields['total'] = (data.get('data') or {}).get('total')
        _job_set(cid, status='done', stage='完成',
                 result=json.dumps(fields, ensure_ascii=False))
        log(f'[DarenProduct] {cid} 完成: {fields.get("name")!r} '
            f'price={fields.get("price")} rate={fields.get("commission_rate")} '
            f'sales={fields.get("sales")}')
    except NeedLogin as e:
        err = f'达人端登录态过期了，跟运营老师说一声扫码重登就好（{e}）'
        log(f'[DarenProduct] {cid} {err}')
        _job_set(cid, status='need_login', error=err)
    except ProductNotFound as e:
        log(f'[DarenProduct] {cid} 平台无此商品: {e}')
        _job_set(cid, status='not_found', error=str(e))
    except BrowserLoopPoisoned:
        raise
    except Exception as e:
        err = f'{type(e).__name__}: {e}'
        log(f'[DarenProduct] {cid} 失败: {err}\n{traceback.format_exc()[:1000]}')
        _job_set(cid, status='failed', error=err)


def _run_product_impl(row):
    """商品库采集（达人端浏览器）。v1=DOM 侦察：打开目标页并留存现场，
    人工确认达人端商品页结构后再升级为完整解析管线。"""
    cid = row['id']
    url, name, shop = row.get('url') or '', row.get('name') or '', row.get('shop') or ''
    _job_set(cid, status='collecting', stage='启动达人端浏览器', started=time.time())
    log(f'[ProductJob] {cid} 开始商品采集: url={url} name={name} shop={shop}')
    try:
        page = _switch_to(DAREN_BROWSER, BROWSER)
        _job_set(cid, stage='打开商品页')
        if url:
            page.goto(url, timeout=60000)
            page.wait_for_load_state('domcontentloaded')
            _human_sleep(3, 5)
        # 无 url 时不导航：直接看当前页（不打断人工登录流程）
        # 侦察阶段：登录检查软处理（cookie 名待 probe 确认，失败也留存现场）
        try:
            _check_login_state(page)
        except NeedLogin as e:
            log(f'[ProductJob] {cid} 登录态未确认（继续侦察）: {e}')
        # 有 url 且停在角色选择页时，自动进入达人工作台（无 url 的纯侦察不点，避免打断人工操作）
        if url and 'roles-select' in page.url:
            _job_set(cid, stage='进入达人工作台')
            page.get_by_text('登录达人工作台', exact=True).first.click(timeout=8000)
            page.wait_for_load_state('domcontentloaded')
            _human_sleep(4, 6)
            log(f'[ProductJob] {cid} 点击达人工作台后 url={page.url}')
        _job_set(cid, stage='留存现场（DOM 侦察）')
        _dump_page(page, f'product_{name or "url"}', cid)
        _job_set(cid, status='recon_done', stage='现场已留存，等待解析规则')
        log(f'[ProductJob] {cid} 侦察完成 url={page.url}')
    except NeedLogin as e:
        err = f'达人端登录态缺失，请先扫码登录: {e}'
        log(f'[ProductJob] {cid} {err}')
        _job_set(cid, status='need_login', error=err)
    except BrowserLoopPoisoned:
        raise
    except Exception as e:
        err = f'{type(e).__name__}: {e}'
        log(f'[ProductJob] {cid} 失败: {err}\n{traceback.format_exc()[:1200]}')
        try:
            if DAREN_BROWSER.page:
                _dump_page(DAREN_BROWSER.page, 'fatal', cid)
        except Exception:
            pass
        _job_set(cid, status='failed', error=err)


COLLECT_REQUESTER_FILL_EMPTY = 'buyin_worker_manual_fill_empty'
COLLECT_REFRESH_FIELDS = [
    'notes', 'ai_summary', 'ai_analysis', 'ai_reason', 'ai_rating', 'ai_tags',
    'name', 'ocr_raw_fields', 'top_products',
]


def _collect_only_empty(row):
    """只补空模式同时看内存标记和持久化 requester，worker 重启后也不能降级成覆盖。"""
    return bool(row.get('only_empty')) or row.get('requester') == COLLECT_REQUESTER_FILL_EMPTY


class CollectIdentityMismatch(RuntimeError):
    """只补空采集页面与目标达人不一致，禁止任何业务写入。"""


def _normalize_collect_identity_name(value):
    """严格归一化：兼容全半角、空白和大小写，不做模糊/包含匹配。"""
    import unicodedata
    return ''.join(unicodedata.normalize('NFKC', str(value or '')).split()).casefold()


def _assert_collect_identity(target_name, actual_page_name,
                             target_douyin_id='', profile_identity=None):
    """写库前最终身份闸：有抖音号必须核验主页真源，同号不同名才按改名放行。"""
    expected = _normalize_collect_identity_name(target_name)
    actual = _normalize_collect_identity_name(actual_page_name)
    expected_id = _normalize_collect_identity_name(target_douyin_id)
    if expected_id:
        identity = profile_identity or {}
        actual_id = _normalize_collect_identity_name(identity.get('actual_douyin_id'))
        source = str(identity.get('id_source') or '')
        source_ok = source in (
            'profile_xhr_aweme_id', 'profile_xhr_account_douyin',
            'profile_visible_douyin_id')
        identity_name = _normalize_collect_identity_name(identity.get('actual_name'))
        if not source_ok or not actual_id or actual_id != expected_id:
            raise CollectIdentityMismatch(
                f'主页抖音号未核验或不一致，已禁止写入: 目标号={target_douyin_id!r}，'
                f'主页号={identity.get("actual_douyin_id")!r}，来源={source!r}')
        if not actual or not identity_name or identity_name != actual:
            raise CollectIdentityMismatch(
                f'主页昵称证据与待写入昵称不一致，已禁止写入: 主页={identity.get("actual_name")!r}，'
                f'待写入={actual_page_name!r}')
        status = identity.get('status')
        if status == 'renamed':
            log(f'  [Collect] 已核验同号改名: {target_name!r} → {actual_page_name!r} ({target_douyin_id})')
            return
        if status != 'matched' or expected != actual:
            raise CollectIdentityMismatch(
                f'身份状态与昵称变化不符，已禁止写入: 目标={target_name!r}，'
                f'实际页面={actual_page_name!r}，状态={status!r}')
        return
    if not expected or not actual or expected != actual:
        raise CollectIdentityMismatch(
            f'页面身份不一致，已禁止写入: 目标={target_name!r}，实际页面={actual_page_name!r}')


def _collect_put_body(fields, only_empty=False, suspect_cache=False, verified_rename=False,
                      name_suspect=None):
    """默认覆盖留版本；只补空仅对“已核验同号改名”额外放行 name。
    name_suspect：昵称相似度软提示（{'ratio','requested','actual'}），服务端落 remark 标黄。"""
    if only_empty:
        body = {**fields, '__preserve_raw_existing': True}
        if verified_rename:
            body['__rename_verified'] = True
    else:
        body = {**fields, '__overwrite_mode': 'collect',
                '__refresh_fields': list(COLLECT_REFRESH_FIELDS)}
    if suspect_cache:
        body['__suspect_cache'] = True
    if name_suspect:
        body['__name_suspect'] = name_suspect
    return body


def _assert_collect_page_safe(page):
    """详情采集复用广场风控闸；命中验证码/滑块/风险提示立即中止，绝不硬闯。"""
    if _square_risk_dom(page):
        raise SquareRiskBlocked('采集页出现验证码/滑块/风险提示，立即停止')


# ── 采集看门狗（老大 2026-12-09 指令：先修管道再重跑）──
# 僵死实测：2026-12-09 嘉鹅单 18:31 启动后 ≥18min 零输出，状态位三矛盾，无看门狗时整队空等。
WATCHDOG_TIMEOUT = int(os.environ.get('BUYIN_WATCHDOG_TIMEOUT', 300))
# 单单硬超时（秒）：超时杀该单浏览器进程、标 failed、继续下一单。
# env 只用于破坏性验证（dq_301d6779cc58 超时必杀取证），生产常驻必须 300。
WATCHDOG_MAX_CONSECUTIVE = 3      # 连续 3 单超时 → 停批报警，等人工复位
WATCHDOG_SHOT_DIR = PROD_DIR / 'data' / 'buyin_browser' / 'archives'
_watchdog_consecutive = 0
_watchdog_stop_batch = False
_WATCHDOG_LOCK = threading.Lock()
_WATCHDOG_EXECUTOR = None         # 惰性单线程池：只载【监督器】；采集体在浏览器线程执行（v2，6046行旧注释有误已更正）


def _watchdog_executor():
    global _WATCHDOG_EXECUTOR
    if _WATCHDOG_EXECUTOR is None:
        _WATCHDOG_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    return _WATCHDOG_EXECUTOR


def _watchdog_screenshot(cid):
    """超时瞬间尽力截图存档；浏览器无响应则返回空串。路径写进失败原因。"""
    for browser in (DAREN_BROWSER, BROWSER):
        page = getattr(browser, 'page', None)
        if page is None:
            continue
        try:
            WATCHDOG_SHOT_DIR.mkdir(parents=True, exist_ok=True)
            path = WATCHDOG_SHOT_DIR / f'watchdog-{cid}-{int(time.time())}.png'
            page.screenshot(path=str(path), timeout=8000)
            log(f'[Watchdog] {cid} 超时截图已存: {path}')
            return str(path)
        except Exception as e:
            log(f'[Watchdog] {cid} 截图失败（{type(e).__name__}），尝试下一个浏览器实例')
    return ''


def _watchdog_kill_browser():
    """杀掉本 worker 的 playwright chromium 实例——僵死的采集调用随即抛错退出，
    既有 BrowserLoopPoisoned 自愈路径负责重建（复用既有机制，不新造轮子）。"""
    import subprocess
    try:
        subprocess.run(['pkill', '-TERM', '-f', 'ms-playwright/chromium'],
                       capture_output=True, timeout=15)
        log('[Watchdog] 已 TERM 本机 playwright chromium（等僵死线程抛错自愈）')
    except Exception as e:
        log(f'[Watchdog] 杀浏览器进程失败: {e}')


def _watchdog_reset():
    global _watchdog_consecutive, _watchdog_stop_batch
    with _WATCHDOG_LOCK:
        _watchdog_consecutive = 0
        _watchdog_stop_batch = False
    log('[Watchdog] 停批已复位')


_WATCHDOG_TIMED_OUT = set()   # 已判超时的 cid：body 被 pkill 解阻收尾时不得覆盖看门狗原因
_WATCHDOG_REASONS = {}         # cid → 看门狗超时原因（wrapper finally 重写用）


def _run_collect_impl(row):
    """看门狗监督器（v2 2026-12-10 live 修正）：采集体【仍在浏览器线程】执行——
    playwright sync API 有线程亲和性，跨线程调用轻则 "Cannot switch to a
    different thread"（12-10 20:05 实锤：离线程跑体，首单即炸），重则 CDP 调用
    永久挂起把监督器一起拖死（同晚 20:05 吉他妈妈单卡 25 分钟、监督器无响应）。
    v2 架构：旁路监督线程守超时（Event.wait 自带超时，绝不被体拖死），超时后
    pkill chromium 让卡死的体抛 TargetClosed 解阻，原因以看门狗为准。"""
    global _watchdog_consecutive, _watchdog_stop_batch
    cid = row['id']
    with _WATCHDOG_LOCK:
        if _watchdog_stop_batch:
            why = (f'watchdog 停批中：连续{WATCHDOG_MAX_CONSECUTIVE}单超时，'
                   f'需 POST /watchdog-reset 人工复位')
            log(f'[Watchdog] {cid} 停批拦截: {row.get("name")}')
            _job_set(cid, status='failed', error=why)
            try:
                api('POST', f'/api/talent-collects/{cid}', {'status': 'failed', 'error': why[:400]})
            except Exception as e:
                log(f'[Watchdog] {cid} 停批拦截回写失败: {e}')
            return
    done_ev = threading.Event()
    _watchdog_executor().submit(_watchdog_supervise, cid, done_ev)
    try:
        _collect_body(row)
    finally:
        done_ev.set()
        with _WATCHDOG_LOCK:
            timed_out = cid in _WATCHDOG_TIMED_OUT
            reason = _WATCHDOG_REASONS.pop(cid, '')
            _WATCHDOG_TIMED_OUT.discard(cid)
        if timed_out:
            # body 被 pkill 解阻后自己的异常收尾（TargetClosed 等）可能已覆盖状态——
            # 以看门狗原因为准重写一次（含超时截图路径，现场证据不丢）
            _job_set(cid, status='failed', error=reason)
            try:
                api('POST', f'/api/talent-collects/{cid}', {'status': 'failed', 'error': reason[:400]})
            except Exception:
                pass
        else:
            with _WATCHDOG_LOCK:
                _watchdog_consecutive = 0


def _watchdog_supervise(cid, done_ev):
    """旁路监督线程：done_ev 超时未置位 ⇒ 判该单僵死。

    每一步都被裹在限时/try 里——12-10 教训：监督器自身任何一步挂死 =
    整个浏览器线程陪葬（queue_loop 就死在 _run_collect_impl 里）。"""
    global _watchdog_consecutive, _watchdog_stop_batch
    if done_ev.wait(WATCHDOG_TIMEOUT):
        return  # 体正常完成（含异常完成），无事发生
    # ── 超时 ──
    shot = ''
    st = threading.Thread(target=_shot_worker, args=(cid,), daemon=True)
    st.start()
    st.join(12)  # join 硬顶：截图线程绝不允许拖死监督器（8s playwright timeout + 余量）
    shot = _SHOT_RESULT.pop(cid, '')
    _watchdog_kill_browser()   # pkill TERM：卡死的 CDP 调用随即抛错，体在浏览器线程解阻
    with _WATCHDOG_LOCK:
        _watchdog_consecutive += 1
        consec = _watchdog_consecutive
        if consec >= WATCHDOG_MAX_CONSECUTIVE:
            _watchdog_stop_batch = True
    reason = f'看门狗超时{WATCHDOG_TIMEOUT}s；超时瞬间截图: {shot or "（浏览器无响应，未截到）"}'
    with _WATCHDOG_LOCK:
        _WATCHDOG_TIMED_OUT.add(cid)
        _WATCHDOG_REASONS[cid] = reason
    log(f'[Watchdog] {cid} {reason}（连续第 {consec} 单）')
    _job_set(cid, status='failed', error=reason)
    try:
        api('POST', f'/api/talent-collects/{cid}', {'status': 'failed', 'error': reason[:400]})
    except Exception as e:
        log(f'[Watchdog] {cid} 超时 failed 回写失败: {e}')
    if consec >= WATCHDOG_MAX_CONSECUTIVE:
        log(f'[Watchdog] ★ 连续{consec}单超时——停批报警，不再承接新单，等待 /watchdog-reset')


_SHOT_RESULT = {}


def _shot_worker(cid):
    """截图搬运工（独立线程，监督器 join 限时）——playwright 对象属浏览器线程，
    跨线程截图大多抛 "Cannot switch"，属预期，失败即空串。"""
    _SHOT_RESULT[cid] = _watchdog_screenshot(cid)


NAME_SUSPECT_THRESHOLD = 0.5
# 昵称相似度软提示线（老大 12-12 A2）：低于=标黄「疑似录错人」——只提示不阻断。
# 背景：同号改名放行分不清「请求方写错名」和「达人真改名」（§241 副产品发现）。


def _name_similarity(a, b):
    """昵称相似度 0..1（去空白小写后 difflib 比率）。软提示用，不做阻断判据。"""
    try:
        na = re.sub(r'\s+', '', str(a or '')).casefold()
        nb = re.sub(r'\s+', '', str(b or '')).casefold()
        if not na or not nb:
            return 0.0
        ratio = difflib.SequenceMatcher(None, na, nb).ratio()
        # 包含关系（短名是长名前缀/子串，如「吉他妈妈」→「吉他妈妈20号…」）：
        # 是同一个人的典型形态，序列比率对长度差惩罚过重，给包含形态保底 0.6（阈值 0.5 之上）。
        if na in nb or nb in na:
            ratio = max(ratio, 0.6)
        return round(ratio, 3)
    except Exception:
        return 1.0   # 算不出就不提示（软提示宁可漏不可误伤）


def _name_suspect_decision(requested, actual):
    """返回 {'ratio','requested','actual'} 或 None。改名放行路径的软提示判据。"""
    if not requested or not actual or str(requested).strip() == str(actual).strip():
        return None
    r = _name_similarity(requested, actual)
    if r < NAME_SUSPECT_THRESHOLD:
        return {'ratio': r, 'requested': requested, 'actual': actual}
    return None


def _collect_body(row):
    cid = row['id']
    name, douyin_id = row['name'], row.get('douyin_id') or ''
    _job_set(cid, status='collecting', stage='启动浏览器', started=time.time())
    log(f'[Job] {cid} 开始采集: {name} {douyin_id}')

    try:
        api('POST', f'/api/talent-collects/{cid}', {'status': 'collecting'})
    except Exception as e:
        log(f'[Job] {cid} 认领失败: {e}')
        # 认领失败必须显式置 failed——早期 return 会把任务永远留在 collecting
        # （僵尸任务：2026-10-18 同行重复认领 409，内存表卡 collecting 40+ 分钟）
        _job_set(cid, status='failed', error=f'认领失败: {e}')
        return

    # ── 采集准入三闸（老大 2026-12-09 指令）：类目宽口径/粉丝线/90天更新 ──
    # 仅「正面证据不满足」才拦截；字段缺失一律放行（采集的存在意义就是补缺口）。
    try:
        import collect_admission as _adm
        _conn = sqlite3.connect(str(DB_PATH), timeout=10)
        _row = _conn.execute(
            "SELECT category, followers, name, updated_at FROM talents "
            "WHERE douyin_id = ? OR name = ? LIMIT 1",
            (douyin_id, name)).fetchone()
        _conn.close()
        if _row:
            _ok, _reasons = _adm.gate(category=_row[0], followers=_row[1],
                                      name=_row[2] or name,
                                      updated_at_ms=_row[3],
                                      now_ms=int(time.time() * 1000))
            if not _ok:
                _why = '；'.join(_reasons)
                log(f'[Job] {cid} 准入闸拦截: {name} — {_why}')
                _job_set(cid, status='failed', error=f'准入闸拦截: {_why}')
                return
    except Exception as _ge:
        log(f'[Job] {cid} 准入闸异常（放行，不阻塞采集）: {_ge}')

    try:
        _job_set(cid, stage='浏览器采集（搜索→主页→逐tab）')
        material = collect_pipeline(cid, name, douyin_id)

        _job_set(cid, stage='AI 结构化提取')
        fields = extract_fields(name, douyin_id, material['tabs_dom'], material['xhr_dump'])
        profile_identity = material.get('profile_identity') or {}
        fields['name'] = profile_identity.get('actual_name') or fields.get('name') or name
        _resolved = _resolve_talent_name(fields.get('name'), name,
                                         material.get('profile_name') or '')
        if _resolved != fields.get('name'):
            fields['name'] = _resolved
            log(f'[Job] {cid} 名字回填为首页昵称: {_resolved}')
        # 抖音号只取已核验主页证据；请求参数保留在任务/归档顶层，不回填冒充页面字段。
        if profile_identity.get('actual_douyin_id'):
            fields['douyin_id'] = profile_identity['actual_douyin_id']
        fields['platform'] = '抖音'

        # ── 昵称相似度软提示（老大 12-12 A2）：标黄「疑似录错人」，只提示不阻断 ──
        _name_suspect = _name_suspect_decision(name, fields.get('name') or name)
        if _name_suspect:
            log(f'[Job] {cid} ⚠️ 疑似录错人(软提示不阻断): 请求名「{name}」vs '
                f'主页名「{_name_suspect["actual"]}」相似度 {_name_suspect["ratio"]:.2f}')

        # ── 视觉补齐：glm-4v-plus 直接读 tab 截图，覆盖 DOM 提取缺失/不准的字段 ──
        _job_set(cid, stage='AI 视觉提取（读截图补齐字段）')
        vf = _vision_extract_fields(material.get('shots') or [])
        merged = 0
        for k, v in vf.items():
            if _vision_junk_value(v):
                continue                    # 零值/占位垃圾：不写入，更不覆盖已有好数据
            # followers 单位事故防护：视觉把 "1.2万" 读成浮点 1.2，比 DOM 值小一个量级时不采纳
            if k == 'followers':
                try:
                    _dom_f = float(fields[k])
                    _vis_f = float(v)
                    if _dom_f >= 1000 and _vis_f < _dom_f / 10:
                        log(f'[Job] {cid} 视觉followers单位疑似丢失({_vis_f})，保留DOM({_dom_f})')
                        continue
                except (TypeError, ValueError):
                    pass
            fields[k] = v
            merged += 1
        if merged:
            log(f'[Job] {cid} 视觉提取补齐/覆盖 {merged} 个字段')
        # 视觉原始提取全量留档（含无专属列的字段：评价明细/视频趋势/标签等），报告端从这里取
        det = material.get('details') or {}
        if vf or det:
            raw_all = dict(vf)
            for _k in ('video_details', 'live_details', 'product_details'):
                if det.get(_k):
                    raw_all[_k] = det[_k]
                    fields[_k] = det[_k]          # 分析输入用（list），normalize 时会滤掉非表列
            fields['ocr_raw_fields'] = json.dumps(raw_all, ensure_ascii=False)

        provenance = f'buyin_worker 自动采集 {time.strftime("%Y-%m-%d %H:%M")}'
        notes = summarize_for_notes(fields)
        notes = (notes + '｜' if notes else '') + provenance
        fields['notes'] = notes
        if material.get('top_products'):
            fields['top_products'] = json.dumps(
                [p.get('detail_text', '')[:500] for p in material['top_products']],
                ensure_ascii=False)
        log(f'[Job] {cid} 提取完成: {list(fields.keys())[:12]}…')
        # ★ fix/2026-12-06 璐妈妈案：详情页有真值绝不走兜底 —— 页头「X万粉丝」确定性
        #   直读优先；读不到才退回性别和回填（仍打 __suspect_cache 标）。
        _dom_fw = _read_followers_from_dom(material.get('tabs_dom'))
        if _dom_fw:
            if fields.get('followers') != _dom_fw:
                log(f'[Job] {cid} followers 以详情页头部直读为准: '
                    f'{fields.get("followers")!r}→{_dom_fw}（不走兜底）')
            fields['followers'] = _dom_fw
            suspect_cache = False
        else:
            suspect_cache = _fill_missing_fields(fields)
        if suspect_cache:
            log(f'[Job] {cid} ⚠️ followers 走了回填兜底（疑似平台缓存页/坏采集），'
                f'本次 PUT 将带 __suspect_cache 标记，派生文本不刷新')
        fields = _normalize_fields(fields)
        # 已知视觉脏值清理：月结算与件单价数值相同 = 量级读错（带百品月结¥129.72 不可能）
        try:
            import re as _re
            _ms = _re.sub(r'[^\d.]', '', str(fields.get('monthly_settlement') or ''))
            if _ms and fields.get('average_price') and int(fields.get('total_products') or 0) > 20 \
                    and abs(float(_ms) - float(fields['average_price'])) < 0.01:
                fields.pop('monthly_settlement', None)
                log(f'[Job] {cid} 清理脏值 monthly_settlement（与件单价同值）')
        except Exception:
            pass

        # ── 团长视角合作评估（ai_analysis/risk_rating 落库，报告端展示）──
        _job_set(cid, stage='AI 合作评估')
        verdict, analysis_text, _reason = analyze_talent(fields)
        if verdict:
            fields['risk_rating'] = verdict
            fields['ai_analysis'] = analysis_text
            log(f'[Job] {cid} 评估结论: {verdict}')

        # ── 写库前身份闸：只补空任务必须核验目标；同号改名可过，异号连 POST 也不允许 ──
        only_empty = _collect_only_empty(row)
        verified_rename = profile_identity.get('status') == 'renamed'
        if only_empty:
            _assert_collect_identity(name, fields.get('name'), douyin_id, profile_identity)
            log(f'[Job] {cid} 页面身份核验通过: {fields.get("name")}')

        # ── 写库：POST 优先（服务端去重），重名/已存在则 PUT 更新（管理员身份，可更新主库）──
        _job_set(cid, stage='写入达人库')
        _write_review = None
        try:
            res = api('POST', '/api/talents', fields, timeout=60, admin=True)
        except urllib.error.HTTPError as e:
            res = {'error': f'http {e.code}'}
        talent_id = res.get('id', '')
        if res.get('duplicate') and res.get('can_update') and talent_id:
            log(f'[Job] {cid} 达人已存在 {talent_id}，以管理员身份执行更新')
            try:
                _put_body = _collect_put_body(
                    fields, only_empty, suspect_cache,
                    verified_rename=only_empty and verified_rename,
                    name_suspect=_name_suspect)
                log(f'[Job] {cid} 写库模式: {"只补空＋同号改名留历史" if only_empty and verified_rename else ("只补空＋粉丝±20%漂移" if only_empty else "覆盖留版本")}')
                put_res = api('PUT', f'/api/talents/{talent_id}', _put_body,
                              timeout=60, admin=True)
                _write_review = put_res.get('needs_manual_review')
                if _write_review:
                    log(f'[Job] {cid} 字段转人工核对: {_write_review}')
                else:
                    log(f'[Job] {cid} 更新完成')
            except Exception as e:
                log(f'[Job] {cid} PUT 更新失败（保留原数据）: {e}')
        elif not talent_id:
            raise RuntimeError(f'达人写入失败: {res.get("error") or str(res)[:200]}')

        # ── 归档 ──
        archive = ARCHIVE_DIR / f'daren_{name}.json'
        try:
            archive.write_text(json.dumps({
                'collect_id': cid, 'name': name, 'douyin_id': douyin_id,
                'talent_id': talent_id, 'collected_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                'fields': fields, 'needs_manual_review': _write_review,
                'material_summary': {
                    'tabs': list(material['tabs_dom'].keys()),
                    'shots': material['shots'],
                },
            }, ensure_ascii=False, indent=1), encoding='utf-8')
        except Exception as e:
            log(f'[Job] {cid} 归档写盘失败（非致命）: {e}')

        api('POST', f'/api/talent-collects/{cid}',
            {'status': 'done', 'talent_id': talent_id})
        _job_set(cid, status='done', talent_id=talent_id,
                 stage='完成（有字段待人工核对）' if _write_review else '完成',
                 shots=material['shots'], needs_manual_review=_write_review)
        log(f'[Job] {cid} 完成 → {talent_id}')

    except NeedLogin as e:
        err = f'百应登录态失效，需要人工在浏览器窗口重新登录: {e}'
        log(f'[Job] {cid} {err}')
        _safe_fail(cid, err)
        _job_set(cid, status='need_login', error=err)
    except BrowserLoopPoisoned:
        raise
    except Exception as e:
        err = f'{type(e).__name__}: {e}'
        log(f'[Job] {cid} 失败: {err}\n{traceback.format_exc()[:1500]}')
        try:
            if BROWSER.page:
                _dump_page(BROWSER.page, 'fatal', cid)
        except Exception:
            pass
        _safe_fail(cid, err)
        _job_set(cid, status='failed', error=err)


def _safe_fail(cid, err):
    try:
        api('POST', f'/api/talent-collects/{cid}', {'status': 'failed', 'error': err[:400]})
    except Exception as e:
        log(f'[Job] {cid} 回写 failed 也失败了: {e}')


def _orphan_reset_sweep():
    """孤儿单复位（§235 backlog 落地，老大「不漏单」验收条）。

    queue_loop 只扫 status='pending'——重启后残留 'collecting' 的行永远不会被
    重扫（12-10 吉他妈妈实锤：卡死 25 分钟 + 进程重启，靠人工 UPDATE 才救回）。
    启动时把「本进程启动之前遗留的 collecting 行」复位为 pending + 留痕，
    交给正常轮询拾起。只认启动前遗留——本进程自己 claim 的行 created_at 更晚；
    看门狗超时路径自己负责写 failed，不与此竞态。
    """
    try:
        now_ms = int(time.time() * 1000)
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        cur = conn.execute(
            "UPDATE talent_collects SET status='pending', "
            "error='[orphan-reset] 进程重启遗留的collecting行,启动时自动复位' "
            "WHERE status='collecting' AND created_at < ?",
            (now_ms,))
        conn.commit()
        n = cur.rowcount
        conn.close()
        if n:
            log(f'[Queue] 孤儿复位 {n} 行（启动遗留 collecting → pending）')
        return n
    except Exception as e:
        log(f'[Queue] 孤儿复位异常（不阻塞轮询）: {e}')
        return 0


def queue_loop():
    log('[Queue] 轮询启动')
    _orphan_reset_sweep()
    while not _running.is_set():
        try:
            pending = db_pending()
            for row in pending:
                if _running.is_set():
                    break
                submit_collect(row)
        except Exception as e:
            log(f'[Queue] 轮询异常: {e}')
        _running.wait(POLL_INTERVAL)
    log('[Queue] 轮询退出')


# ─────────────────────────────── 控制口 ───────────────────────────────
class ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # ⚠️ 路径归一：路由匹配用**去掉 query** 的路径，
        #   query 单独存 self._qs（否则 `/daren-fetch?tag=xxx` 匹配不上 ⇒ 404，
        #   而 `/daren-net?limit=200` 的 limit 也读不到）
        _raw = self.path
        self._qs = _raw.split('?', 1)[1] if '?' in _raw else ''
        self._path = _raw.split('?', 1)[0]
        if self._path == '/health':
            with _job_lock:
                up, logged_in = STATE.get('browser_up'), STATE.get('logged_in')
                dup, dlogged = STATE.get('daren_browser_up'), STATE.get('daren_logged_in')
                ident = STATE.get('captain_identity', 'unknown')
                ident_streak = STATE.get('identity_unknown_streak', 0)
                jobs = {k: {kk: vv for kk, vv in v.items() if kk != 'shots'}
                        for k, v in JOBS.items()}
            if ident == 'unknown' and ident_streak >= 3:
                # 老大 12-12 A1：恒 unknown 不显示 bare unknown，明示探针未启用
                ident_out = 'unavailable'
                ident_note = ('identity 探针未启用（连续多次恒 unknown，P3 显示层欠账 §241；'
                              '写库身份闸走 XHR 真源，不受影响）')
            else:
                ident_out = ident
                ident_note = ''
            self._json(200, {
                'ok': True, 'browser_up': up, 'logged_in': logged_in,
                'daren_browser_up': dup, 'daren_logged_in': dlogged,
                'identity': ident_out,
                'identity_note': ident_note,
                # credits 探针（老大 12-12）：agent 没钱时健康口必须亮红，
                # 别再让「登录态掉了」这种表象背锅（12-11/12 三班白挂三天的根因）
                'credits': {'agent': SQUARE_DUTY_AGENT,
                          'balance': STATE.get('credits_balance'),
                          'low_threshold': CREDITS_LOW_THRESHOLD,
                          'low': STATE.get('credits_low', False)},
                'ready': bool(up and logged_in and ident == 'captain'),
                'daren_probe': STATE.get('daren_probe'),
                'daren_api_probe': STATE.get('daren_api_probe'),
                'captain_probe': STATE.get('captain_probe'),
                'captain_shot': STATE.get('captain_shot'),
                'captain_click': STATE.get('captain_click'),
                'queue_pending': len(db_pending()),
                'jobs': jobs,
            })
            return
        if self._path == '/identity-check':
            from urllib.parse import parse_qs
            check_id = (parse_qs(self._qs).get('douyin_id') or [''])[0]
            with _job_lock:
                out = dict((STATE.get('identity_checks') or {}).get(check_id) or {})
            self._json(200, out or {'ok': False, 'status': 'not_found',
                                    'requested_douyin_id': check_id})
            return
        if self._path.startswith('/daren-net'):
            # 常驻流量日志（人工手动操作也能抓到接口）
            qs = self._qs
            limit = 120
            q = ''
            for kv in qs.split('&'):
                if kv.startswith('limit='):
                    try:
                        limit = max(1, min(800, int(kv[6:])))
                    except Exception:
                        pass
                elif kv.startswith('q='):
                    q = kv[2:]
            with _job_lock:
                net = list(DAREN_BROWSER.net_log)
                enabled = DAREN_BROWSER.net_enabled
            if q:
                net = [r for r in net if q in r.get('u', '') or q in (r.get('b') or '')]
            self._json(200, {'ok': True, 'enabled': enabled, 'total': len(net),
                             'log': net[-limit:]})
            return
        if self._path == '/daren-kol':
            # 「带货内容」全量响应取件（一次性消费）：?product_id= 或
            # ?promotion_id= 任一键命中即弹出返回；?clear=1 清空。
            from urllib.parse import parse_qs
            qs = parse_qs(self._qs)
            with _job_lock:
                cap = DAREN_BROWSER.kol_capture
                if qs.get('clear'):
                    cap.clear()
                    self._json(200, {'ok': True, 'cleared': True})
                    return
                key = (qs.get('product_id') or qs.get('promotion_id')
                       or [''])[0]
                ent = cap.pop(key, None) if key else None
            if ent:
                self._json(200, {'ok': True, **ent})
            else:
                self._json(200, {'ok': False,
                                 'pending': sorted(set(
                                     k for k in cap.keys()))})
            return
        if self._path == '/daren-shot':
            with _job_lock:
                out = STATE.get('daren_shot')
            self._json(200, out or {'error': 'not run yet'})
            return
        if self._path == '/daren-fetch':
            with _job_lock:
                tags = STATE.get('daren_fetch_tags') or {}
                qtag = ''
                from urllib.parse import parse_qs
                qtag = (parse_qs(self._qs).get('tag') or [''])[0]
                out = tags.get(qtag) if qtag else STATE.get('daren_fetch')
            self._json(200, out or {'error': 'not run yet'})
            return
        if self._path == '/daren-search':
            with _job_lock:
                out = STATE.get('daren_search')
            self._json(200, out or {'error': 'not run yet'})
            return
        if self._path == '/daren-click':
            with _job_lock:
                out = STATE.get('daren_click')
            self._json(200, out or {'error': 'not run yet'})
            return
        if self._path.startswith('/jobs/'):
            cid = self._path[len('/jobs/'):]
            with _job_lock:
                job = dict(JOBS.get(cid) or {})
            self._json(200, job or {'error': 'not found'})
            return
        if self._path.startswith('/shots/'):
            fname = os.path.basename(self._path[len('/shots/'):])
            fpath = SHOTS_DIR / fname
            if fpath.is_file():
                data = fpath.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._json(404, {'error': 'not found'})
            return
        self._json(404, {'error': 'unknown'})

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        body = {}
        if length:
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                pass
        if self.path == '/identity-check':
            check_id = str(body.get('douyin_id') or '').strip()
            check_name = str(body.get('name') or '').strip()
            if not check_id:
                self._json(400, {'ok': False, 'error': 'missing douyin_id'})
                return
            JOB_Q.put({'_identity_check': True, 'douyin_id': check_id, 'name': check_name})
            self._json(200, {'ok': True, 'msg': '只读身份核对已入队，不进入采集队列',
                             'douyin_id': check_id})
            return
        if self.path == '/open':
            # 浏览器操作统一进工作线程，避免跨线程 greenlet 错误
            JOB_Q.put({'_open_browser': True})
            self._json(200, {'ok': True, 'msg': '浏览器正在打开'})
            return
        if self.path == '/open-daren':
            # 打开达人端浏览器（独立 profile），供人工扫码登录达人工作台
            JOB_Q.put({'_open_daren_browser': True})
            self._json(200, {'ok': True, 'msg': '达人端浏览器正在打开，请扫码登录'})
            return
        if self.path == '/graceful-daren':
            # 优雅关闭达人端浏览器：触发 cookie 落盘，重启 worker 不丢登录态
            JOB_Q.put({'_graceful_daren': True})
            self._json(200, {'ok': True, 'msg': '达人端浏览器正在优雅关闭（cookie 落盘）'})
            return
        if self.path == '/probe-daren':
            # 只读探测：当前 URL + cookie 名，不导航不点击（登录诊断用）
            JOB_Q.put({'_probe_daren': True})
            self._json(200, {'ok': True, 'msg': 'probe 已入队，结果见 GET /health 的 daren_probe'})
            return
        if self.path == '/watchdog-reset':
            _watchdog_reset()
            self._json(200, {'ok': True, 'msg': 'watchdog 停批已复位'})
            return
        if self.path == '/probe':
            # 团长端只读探测（镜像 /probe-daren）：不导航不点击
            JOB_Q.put({'_probe_captain': True})
            self._json(200, {'ok': True, 'msg': 'probe 已入队，结果见 GET /health 的 captain_probe'})
            return
        if self.path == '/shot':
            # 团长端截图（不切换浏览器）：结果见 GET /health 的 captain_shot
            JOB_Q.put({'_captain_shot': True, 'name': str(body.get('name') or 'captain')})
            self._json(200, {'ok': True, 'msg': '截图已入队，结果见 GET /health 的 captain_shot'})
            return
        if self.path == '/daren-shot':
            JOB_Q.put({'_daren_shot': True, 'name': str(body.get('name') or 'daren')})
            self._json(200, {'ok': True, 'msg': '截图已入队，结果见 GET /daren-shot'})
            return
        if self.path == '/daren-search':
            # ★ 达人端「按商品ID 搜商品」页面实证（2026-10-24 老大要的截图）
            #   body: {pid: 商品ID, tag: 标签}
            pid = str(body.get('pid') or '').strip()
            target_url = str(body.get('url') or '').strip()
            cand = [str(u) for u in (body.get('urls') or []) if str(u or '').strip()]
            if not pid and not target_url and not cand:
                self._json(400, {'error': 'missing pid'})
                return
            JOB_Q.put({'_daren_search': True, 'pid': pid,
                       'tag': str(body.get('tag') or 'pid'),
                       'url': target_url,
                       'urls': cand})
            self._json(200, {'ok': True, 'msg': '搜索已入队，结果见 GET /daren-search'})
            return
        if self.path == '/click':
            # 团长端按文字点击 / 按 URL 导航（不切换浏览器）：
            # 结果见 GET /health 的 captain_click。
            # 登录引导用法：POST /click {"url": "https://buyin.jinritemai.com/dashboard/..."}
            # ——未登录会被平台弹到 passport 登录墙（扫码页）。
            JOB_Q.put({'_captain_click': True, 'text': str(body.get('text') or ''),
                       'nth': int(body.get('nth') or 0),
                       'wait': float(body.get('wait') or 4.0),
                       'url': str(body.get('url') or ''),
                       'selector': str(body.get('selector') or ''),
                       'sel_nth': int(body.get('sel_nth') or 0),
                       'x': body.get('x'), 'y': body.get('y'),
                       'dump_links': bool(body.get('dump_links'))})
            self._json(200, {'ok': True, 'msg': '点击已入队，结果见 GET /health 的 captain_click'})
            return
        if self.path == '/daren-click':
            # ★ 达人端「按文字点元素 + 抓它触发的接口」
            #   body: {text, nth?, tag?, wait?}
            ctext = str(body.get('text') or '').strip()
            if not ctext:
                self._json(400, {'error': 'missing text'})
                return
            JOB_Q.put({'_daren_click': True, 'text': ctext,
                       'nth': int(body.get('nth') or 0),
                       'tag': str(body.get('tag') or 'click'),
                       'wait': float(body.get('wait') or 4.0),
                       'url': str(body.get('url') or '').strip()})
            self._json(200, {'ok': True, 'msg': '点击已入队，结果见 GET /daren-click'})
            return
        if self.path == '/daren-fetch':
            # 在达人端页面上下文里 fetch 任意接口（带登录 cookie）
            path = str(body.get('path') or '').strip()
            method = str(body.get('method') or 'GET').strip().upper()
            if not path:
                self._json(400, {'error': 'missing path'})
                return
            JOB_Q.put({'_daren_fetch': True, 'path': path, 'method': method,
                       'body': body.get('body'),
                       'tag': str(body.get('tag') or '').strip()})
            self._json(200, {'ok': True, 'msg': 'fetch 已入队，结果见 GET /daren-fetch'})
            return
        if self.path == '/daren-net':
            # 常驻流量监听开关 + 清空
            if 'enable' in body:
                DAREN_BROWSER.net_enabled = bool(body.get('enable'))
            if body.get('clear'):
                with _job_lock:
                    DAREN_BROWSER.net_log.clear()
            self._json(200, {'ok': True, 'enabled': DAREN_BROWSER.net_enabled,
                             'msg': '已应用（监听需浏览器已启动才生效）'})
            return
        if self.path == '/probe-product-api':
            # 探测达人端「按商品ID 查商品」的真实接口（找接口用，不是业务链路）
            url = str(body.get('url') or '').strip()
            pid = str(body.get('product_id') or '').strip()
            click_text = str(body.get('click_text') or '').strip()
            click_seq = str(body.get('click_seq') or '').strip()
            search_text = str(body.get('search_text') or '').strip()
            JOB_Q.put({'_probe_product_api': True, 'url': url, 'product_id': pid,
                       'click_text': click_text, 'click_seq': click_seq,
                       'search_text': search_text})
            self._json(200, {'ok': True, 'msg': '探测已入队，结果见 GET /health 的 daren_api_probe'})
            return
        if self.path == '/collect-daren-api':
            # 通用达人端接口采集（2026-10-24）：{path, method?, body?, query?}
            # 只允许白名单路径 —— 不是任意代理
            path = str(body.get('path') or '').strip()
            if not path:
                self._json(400, {'error': 'missing path'})
                return
            if path not in DAREN_API_ALLOWED:
                self._json(403, {'error': f'path 不在白名单: {path}',
                                 'allowed': list(DAREN_API_ALLOWED)})
                return
            cid = f"dapi_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_daren_api': True, 'id': cid, 'path': path,
                            'method': str(body.get('method') or 'GET').upper(),
                            'body': body.get('body') or {},
                            'query': body.get('query') or {}})
            self._json(200, {'ok': True, 'collect_id': cid})
            return
        if self.path == '/collect-product-id':
            # 商品ID → 达人端选品广场接口 → 结构化商品数据（不走 LLM）
            pid = str(body.get('product_id') or '').strip()
            if not pid:
                self._json(400, {'error': 'missing product_id'})
                return
            try:
                size = max(1, min(30, int(body.get('size') or 5)))
            except Exception:
                size = 5
            cid = f"pid_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_daren_product': True, 'id': cid,
                            'product_id': pid, 'size': size})
            self._json(200, {'ok': True, 'collect_id': cid})
            return
        if self.path == '/collect-product-url':
            # 商品链接采集：{url} → 团长端浏览器打开 → LLM 提取 → GET /jobs/<id> 取 result
            url = str(body.get('url') or '').strip()
            if not url:
                self._json(400, {'error': 'missing url'})
                return
            cid = f"pur_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_product_url': True, 'id': cid, 'url': url})
            self._json(200, {'ok': True, 'collect_id': cid})
            return
        if self.path == '/collect-product':
            # 商品采集：{url? 或 name+shop?} → 入队由达人端浏览器执行
            url = str(body.get('url') or '').strip()
            name = str(body.get('name') or '').strip()
            shop = str(body.get('shop') or '').strip()
            if not url and not name:
                self._json(400, {'error': 'missing url or name'})
                return
            cid = f"pcr_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_product': True, 'id': cid, 'url': url,
                            'name': name, 'shop': shop})
            self._json(200, {'ok': True, 'collect_id': cid})
            return
        if self.path == '/collect':
            name = str(body.get('name', '')).strip()
            if not name:
                self._json(400, {'error': 'missing name'})
                return
            cid = f"tcr_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            douyin_id = str(body.get('douyin_id') or '').strip()
            only_empty = body.get('only_empty') is True
            requester = (COLLECT_REQUESTER_FILL_EMPTY if only_empty
                         else 'buyin_worker_manual')
            now = int(time.time() * 1000)
            conn = sqlite3.connect(str(DB_PATH), timeout=10)
            try:
                conn.execute(
                    'INSERT INTO talent_collects (id, name, douyin_id, status, requester, created_at, updated_at) '
                    'VALUES (?,?,?,?,?,?,?)',
                    (cid, name, douyin_id, 'pending', requester, now, now))
                conn.commit()
            finally:
                conn.close()
            submit_collect({'id': cid, 'name': name, 'douyin_id': douyin_id,
                            'only_empty': only_empty, 'requester': requester})
            self._json(200, {'ok': True, 'collect_id': cid, 'only_empty': only_empty})
            return
        if self.path == '/square-scan':
            # 达人广场扫描：{category?: 主推类目名, quota?: ≤5} → 团长端有头浏览器
            # 真人化节奏执行（条间 30-120s、工作时段 9-21），结果 GET /jobs/<id>
            category = str(body.get('category') or '').strip()
            quota = _square_quota(body.get('quota'))
            if _square_scan_paused():
                self._json(200, {'ok': False, 'status': 'paused',
                                 'error': ('陌生采集全停（老大 2026-12-12 拍板，采集质量五条达标前不开闸）：'
                                           f'{SQUARE_SCAN_PAUSE_FLAG.name} 在位。'
                                           '恢复=人工删旗标+重启三班闹钟')})
                return
            if not _square_work_hours_ok():
                self._json(200, {'ok': False, 'status': 'refused',
                                 'error': (f'工作时段外（铁律 {SQUARE_WORK_HOUR_START}:00-'
                                           f'{SQUARE_WORK_HOUR_END}:00），本次未执行')})
                return
            cid = f"ssq_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_square_scan': True, 'id': cid,
                            'category': category, 'quota': quota,
                            'decide': bool(body.get('decide'))})
            self._json(200, {'ok': True, 'collect_id': cid, 'quota': quota})
            return
        if self.path == '/square-decide':
            # 修订2 员工驱动：小拓 agent 对单个候选下判定
            # {candidate: {...scan返回的候选item...}, verdict: 值得联系|存疑|排除, reason: 一句话}
            out, code = _square_decide(body or {})
            self._json(code, out)
            return
        if self.path == '/square-report':
            # 修订2 员工驱动：日报交付（小拓自己写、自己交——不许脚本代写「建议人工过目」）
            # {summary: 一句话, detail: 日报全文, agent_id?: 默认 emp_xiaotuo}
            summary = str((body or {}).get('summary') or '').strip()
            detail = str((body or {}).get('detail') or '').strip()
            agent_id = str((body or {}).get('agent_id') or 'emp_xiaotuo').strip()
            recommendations = (body or {}).get('recommendations')
            run_id = str((body or {}).get('run_id') or '').strip()  # P2-④② 可选回填
            if not summary or not detail:
                self._json(400, {'error': 'summary 和 detail 必填'})
                return
            try:
                _square_write_report(summary[:500], detail[:2000], agent_id,
                                     recommendations=recommendations, run_id=run_id)
            except Exception as e:
                log(f'[SquareReport] 写日报失败: {e}')
                self._json(500, {'ok': False, 'error': str(e)})
                return
            self._json(200, {'ok': True})
            return
        if self.path == '/square-lookup':
            # 单2 2026-11-23：按名回搜拿抖音号（dry-run 通路）——{names: [...] ≤10}
            # → collect_id（轮询 /jobs/<id>）。只采集不写库。
            names = (body or {}).get('names') or []
            if not isinstance(names, list) or not names:
                self._json(400, {'error': 'names 必填（非空数组，≤10 个名字）'})
                return
            if len(names) > 10:
                self._json(400, {'error': '单次最多 10 个名字（真人化节奏）'})
                return
            cid = f"sql_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_square_lookup': True, 'id': cid, 'names': names})
            self._json(200, {'ok': True, 'collect_id': cid})
            return
        if self.path == '/square-contact':
            # 主管 2026-11-21 授权：广场详情页点「小眼睛」取联系方式（只读回填 contact）
            # {items: [{达人ID, 抖音号, 昵称}]} → collect_id（轮询 /jobs/<id>）
            items = (body or {}).get('items') or []
            if not isinstance(items, list) or not items:
                self._json(400, {'ok': False, 'error': 'items 必填（非空数组）'})
                return
            if not _square_work_hours_ok():
                self._json(200, {'ok': False, 'status': 'refused',
                                 'error': (f'工作时段外（铁律 {SQUARE_WORK_HOUR_START}:00-'
                                           f'{SQUARE_WORK_HOUR_END}:00），本次未执行')})
                return
            cid = f"sqc_{int(time.time()*1000)}_{secrets.token_hex(3)}"
            submit_collect({'_square_contact': True, 'id': cid,
                            'items': items[:5]})
            self._json(200, {'ok': True, 'collect_id': cid})
            return
        if self.path == '/teardown':
            # 视频拆解：{talent_id?|name?, douyin_id?, top_n?} → 建 job 入队，worker 逐条抓+分析
            talent_id = str(body.get('talent_id') or '').strip()
            name = str(body.get('name') or '').strip()
            douyin_id = str(body.get('douyin_id') or '').strip()
            try:
                top_n = max(1, min(int(body.get('top_n') or 3), 10))
            except (TypeError, ValueError):
                top_n = 3
            if not talent_id and not name:
                self._json(400, {'error': 'missing talent_id or name'})
                return
            if not name:
                conn = sqlite3.connect(str(DB_PATH), timeout=10)
                try:
                    r = conn.execute('SELECT name, douyin_id FROM talents WHERE id = ?',
                                     (talent_id,)).fetchone()
                finally:
                    conn.close()
                if not r:
                    self._json(404, {'error': 'talent not found'})
                    return
                name = r[0] or ''
                douyin_id = douyin_id or (r[1] or '')
            if not name:
                self._json(400, {'error': '达人名称为空且库里查不到'})
                return
            _ensure_video_tables()
            conn = sqlite3.connect(str(DB_PATH), timeout=10)
            try:
                dup = conn.execute(
                    "SELECT id FROM video_jobs WHERE talent_id = ? AND status = 'running' "
                    "ORDER BY created_at DESC LIMIT 1", (talent_id,)).fetchone()
                if dup:
                    self._json(200, {'ok': True, 'job_id': dup[0], 'duplicate': True})
                    return
                jid = f"vjob_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
                now = int(time.time() * 1000)
                conn.execute(
                    'INSERT INTO video_jobs (id, talent_id, talent_name, top_n, status, stage, created_at, updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?)',
                    (jid, talent_id, name, top_n, 'running', '排队中', now, now))
                conn.commit()
            finally:
                conn.close()
            submit_collect({'_teardown': True, 'job_id': jid, 'talent_id': talent_id,
                            'name': name, 'douyin_id': douyin_id, 'top_n': top_n})
            self._json(200, {'ok': True, 'job_id': jid})
            return
        if self.path == '/teardown_url':
            # 直链视频拆解：{url} → 下载+转写+画面+报告，结果落 talent_videos/video_jobs
            url = str(body.get('url', '')).strip()
            if 'douyin.com' not in url:
                self._json(400, {'error': '只支持抖音视频链接'})
                return
            _ensure_video_tables()
            jid = f"vjob_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
            now = int(time.time() * 1000)
            conn = sqlite3.connect(str(DB_PATH), timeout=10)
            try:
                conn.execute(
                    'INSERT INTO video_jobs (id, talent_id, talent_name, top_n, status, stage, created_at, updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?)',
                    (jid, '', '(直链)', 1, 'running', '排队中', now, now))
                conn.commit()
            finally:
                conn.close()
            submit_collect({'_teardown_url': True, 'job_id': jid, 'url': url})
            self._json(200, {'ok': True, 'job_id': jid})
            return
        self._json(404, {'error': 'unknown'})


def main():
    log('=' * 50)
    log('buyin_worker 启动')
    # 探测 LLM 配置（★ 智谱已去掉: 探文字链）
    try:
        cfgs = _text_fallback_cfgs()
        if not cfgs:
            raise RuntimeError('LLM 文字链无可用通道'
                               '（.env MINIMAX_CP_API_KEY 缺失 / Code 订阅凭据缺失'
                               ' / kimi 与 minimax 无可用 key）')
        # ★ 2026-10-22：环是 dict（唯一事实来源），日志按 label 打印更可读
        log(f'LLM 文字链配置 OK ({len(cfgs)} 环: ' +
            ', '.join(f"{c.get('label')}[{c.get('protocol')}]" for c in cfgs) + ')')
    except Exception as e:
        log(f'!! LLM 配置异常: {e}')
    server = ThreadingHTTPServer((CONTROL_HOST, CONTROL_PORT), ControlHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f'控制口 http://{CONTROL_HOST}:{CONTROL_PORT}')
    _ensure_browser_thread()
    try:
        queue_loop()
    except KeyboardInterrupt:
        pass
    finally:
        _running.set()
        JOB_Q.put(None)
        try:
            if _browser_thread:
                _browser_thread.join(timeout=10)
        except Exception:
            pass
        BROWSER.close()
        DAREN_BROWSER.close()
        log('buyin_worker 退出')


if __name__ == '__main__':
    main()
