"""LLM 通道（降级环）的**唯一事实来源**。

为什么要单独成文件（2026-10-22 老大拍板「kimi 现在没额度，只能你来」）：

仓库里一度有**两份**独立的降级环实现：

1. `daren_bot/executors.py:_fallback_rings_daren` —— 问答 / 选品结论链
   环 0 = MiniMax 套餐 API（Anthropic 协议）
   环 1 = **Code 订阅 OAuth（= 贾维斯自己）**
   环 2 = 套餐 key 走 OpenAI 协议（协议冗余）
   环 3/4 = kimi + minimax 开放平台（当前全灭，保留）

2. `buyin_worker.py:_text_fallback_cfgs` —— **商品采集 / 报告摘要链**
   环 0 = 套餐 key（OpenAI 协议）
   环 1 = kimi（429）
   环 2/3 = minimax 开放平台（402）

**两份环不一致的代价（实测）**：

- 问答链有「贾维斯自己」（Code 订阅 Anthropic）这条**长期可用**的环；
  采集 / 摘要链**没有** —— 一旦套餐 key 出问题（余额/额度/套餐到期），
  采集链只剩 kimi(429) + 开放平台(402) → **全灭**，
  而「报告摘要」正是这条链生成的（`summarize_for_notes` → `llm_chat_fb`）。
- 更糟的是：`buyin_worker` 的环**只支持 OpenAI 协议**
  （`_openai_chat` 打 `/chat/completions`），
  而 Code 订阅那条环**是 Anthropic 协议**（打 `/messages`）——
  就算把 key 塞进去也调不通。**协议差异才是根因。**

本模块把「环的构造 + 凭据读取 + 两种协议调用」收敛成一份，
`executors.py` 与 `buyin_worker.py` 都从这里取 —— 改一处必改两处。

──────────────────── 设计约束（改动前必读）────────────────────

1. **凭据只进 .env / 本地未跟踪文件**，代码里只读不算（AGENTS.md §7）。
   本模块**不落任何密钥**，只提供「去哪儿读」的路径。

2. **Code 订阅 token 绝不缓存**：token 是 30 分钟量级的短期凭据，
   Code 桌面端会自行续期并**重写 auth.json**（旧 token 随之作废）。
   缓存下来会在下一次调用变成 401 —— 表现为「刚开始还能用、跑一会儿全灭」，
   极易误判成「额度又没了」。→ `_code_sub_token()` **每次调用实时读盘**。

3. **401 要重读凭据再试一次**，而不是直接判定该环失败
   （读盘到发请求之间可能刚好过期）。

4. **HTTP 200 ≠ 成功**：MiniMax 会在 body 里塞 `base_resp.status_code`
   （1008 insufficient balance 等），状态码仍是 200。只看 HTTP 码会把它
   当成功 → 拿到空 content → 报「空内容」，把**余额问题伪装成模型问题**。

5. **两种鉴权头都要能发**：Anthropic 规范形态 `x-api-key`（套餐 API key）
   与 `Authorization: Bearer`（Code OAuth token）—— 环里用 `auth` 显式声明，
   **不靠猜**。

──────────────────── 环序（LIFO 降级，最稳的排最前）────────────────────

  环 0  套餐 API（Anthropic）—— 长期凭据，官方 M Plan 接入路径，最快
  环 1  Code 订阅 OAuth（= 贾维斯自己）—— 套餐 key 失效时的备份
  环 2  套餐 API（OpenAI）—— 协议冗余：Anthropic 端点挂了还能活
  环 3+ kimi / minimax 开放平台 —— 当前 429 月度耗尽 / 402 余额不足，保留但不指望

★★ **「有几环」≠「有几家」**（2026-10-25 实测教训）：
  环 0/1/2 **全是 MiniMax 一家**（套餐 API / Code 订阅 / 同一把 key 的另一条协议）
  —— MiniMax 一家出问题时这三环会**同时死**。
  ⇒ 每个环都带 `vendor` 字段，探针按 vendor 统计**独立服务商数**，
    那才是「要不要买第二家 API」的真判据。

⚠️ **独立服务商 = 2（minimax + kimi）** —— 2026-10-27 12:2x 实测更新：
  - 2026-10-26 老大拍板的那条**不变**：智谱资源包**只做知识库 embedding**，
    不得拿来做 LLM 对话 ⇒ 智谱环已摘除（防复活后门）。
  - **但「能顶几家」变了**：kimi 月度额度 **2026-10-27 12:2x 自行恢复**
    （实测 `.env` 4 把 kimi key 全活 + 降级链活探针环3 ✅）
    ⇒ **独立服务商从 1 家（MiniMax）变回 2 家** ⇒ **冗余恢复 ⇒ 不用再买第二家 API**。
  - ★★ **2026-10-27 12:3x live 门禁实测**：环0 minimax 套餐 **429**（Token Plan 波动）
    ⇒ 链**自动落到环1 code-sub（✅）与环3 kimi（✅）** ⇒ **可用环 2/6、服务商仍 2 家 ⇒ 没停**
    ⇒ 这就是「首选环挂掉不跟着停」的**活证据**（不是模拟）。
  - ⇒ ★ **纪律**：**live 状态不写死在这里** ⇒ 要看此刻谁活着，跑
    `daren_bot/tools/probe_llm_channels.py`（或 `-m live` 门禁）。
  ⇒ 智谱只保留在**服务端视觉 QA**（witness OCR 逐字校验）—— 那是**校验**不是对话，
    且实测 glm-4v-flash 的转录精度明显优于 MiniMax-M3
    （MiniMax 会把「验收」转成「验饭」、「接的品」转成「接的作品」——
     witness 是**权威依据**，错字会把正确字段「修」错）。
    视觉 QA 的配置源**独立**（`settings.visionQA`）⇒ 不与对话链共用一份档位表，
    对话链改配置不会再把它一起带断（2026-10-26 实测踩过）。

`vision` 链单独一套（识图要能读图的模型）。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import llm_usage
from .llm_text import strip_think


def _kimi_enabled() -> bool:
    """kimi 环总闸（2026-10-27 老大拍板：kimi 月度额度留给开发，16 天烧光一个月的教训）。

    默认**关闭**：daren_bot 运行时的问答/选品/识图全走 minimax 系。
    只有显式 DAREN_USE_KIMI=1（应急兜底 / live 探针）才放行，
    且放行时 kimi 也必须排在**所有 minimax 环之后**（最后一位）。"""
    return os.environ.get('DAREN_USE_KIMI', '').strip() == '1'

# ───────────────────────── 通道常量 ─────────────────────────

#: MiniMax 套餐 API（sk-cp-…）—— Anthropic 协议（官方 M Plan Claude Code base）
CP_ANTHROPIC_BASE = 'https://api.minimax.cn/anthropic/v1'
#: 同一把 key 走 OpenAI 协议（协议冗余环，实测同 key 也通）
CP_OPENAI_BASE = 'https://api.minimaxi.com/v1'
CP_DEFAULT_MODEL = 'MiniMax-M3'
CP_MODELS = ('MiniMax-M3', 'MiniMax-M3.1-Flash')

#: Code 订阅通道（= 贾维斯自己）—— Anthropic 协议，Bearer 鉴权
#:
#: ★ 2026-10-27：常量与**读凭据逻辑**收敛到 `code_sub_credential`（仓库根，单一事实来源）——
#:   因为 `solobrave-server.py` 的代理 ProviderChain 也要用同一份（救木木那条链），
#:   两处各写一份 = 又一次「同源同 bug」。
#:   ⚠️ 本模块仍**保留这两个名字**（从共享模块 import）：
#:      ① `tests/test_llm_channels.py` 会 monkeypatch `llm_channels.CODE_SUB_AUTH_DIR`
#:         ⇒ 必须是**本模块的模块级名字**，薄壳 `code_sub_token()` 运行时读它；
#:      ② `scripts/mutate_llm_ring_guards.py` 的 M11 变异按**字面量**改 base
#:         ⇒ 变异目标已改指 `code_sub_credential.py`（同一 commit 内改，不留恒真绿）。
from code_sub_credential import (  # noqa: F401  (CODE_SUB_BASE 供外部引用)
    CODE_SUB_AUTH_DIR,
    CODE_SUB_BASE,
    code_sub_token as _code_sub_token_impl,
)

CODE_SUB_MODELS = ('MiniMax-M3', 'MiniMax-M3.1-Flash', 'MiniMax-M2.7')
CODE_SUB_DEFAULT_MODEL = 'MiniMax-M3'

#: ⚠️ 智谱（GLM）**已从降级链摘除**（2026-10-26 老大拍板）
#:
#: 口径：老大买的智谱资源包**只做知识库 embedding**，不得拿来做 LLM 对话。
#:   ⇒ 文字链 / 识图链的智谱环全部摘除，本模块不再持有任何智谱凭据常量。
#:
#: 历史结论留档（2026-10-25 实测，避免以后重复踩）：
#:   - 智谱 key **不绑模型**：`.env` 那把 `SOLOBRAVE_EMBEDDING_API_KEY`
#:     打 `/chat/completions` 也通（实测 glm-4-flash 200）。
#:   - 但**资源包按模型算**：该模型没包 → HTTP 429 + code=1113「余额不足或无可用资源包」。
#:     实测有包：glm-4-flash / glm-4.5-flash / glm-4v-flash；
#:     实测无包：glm-4-plus / glm-4-air / glm-4v-plus。
#:   - base 必须剥掉 `/embeddings` 后缀，否则拼出
#:     `/v4/embeddings/chat/completions` → HTTP 404。
#:   ⇒ 这些坑对**服务端视觉 QA**（独立配置源 `settings.visionQA`）依然成立，
#:     那边的实现见 `solobrave-server.py::_vision_qa_cfg`。

#: 识图走 OpenAI 协议（同一把套餐 key 实测能读图）
VISION_MODELS = ('MiniMax-M3', 'MiniMax-M3.1-Flash')

#: 服务商归属 —— **「有几环」≠「有几家」**
#:
#: ★ 为什么要显式写死这个字段（2026-10-25 实测教训）：
#:   降级链曾有 6 个环、3 个可用，看着很冗余，但**全来自 MiniMax**
#:   （api.minimax.cn = 套餐 API、agent.minimax.cn = Code 订阅、
#:     api.minimaxi.com = 同一把 key 的另一条协议）。
#:   ⇒ MiniMax 一家出问题时，其余「环」会**同时死** —— 冗余是假的。
#:   ⇒ 探针按 `vendor` 统计**独立服务商数**，才是「要不要买 API」的真判据。
VENDOR_MINIMAX = 'minimax'
VENDOR_KIMI = 'kimi'

#: 额度池标识 —— **「同一家」≠「同一个池」**（2026-10-25 实测教训之二）
#:
#: ★ 两个维度回答的是两个不同的问题，混用必错：
#:   `vendor`（服务商）→ 答「一家挂了是不是全家死」：
#:       api.minimax.cn / agent.minimax.cn / api.minimaxi.com 都是 MiniMax，
#:       MiniMax 整体故障时这三家一起没 ⇒ 判「要不要买第二家 API」看这个。
#:   `pool`（额度池）→ 答「还剩几种能顶的额度」：
#:       套餐 CP key 与开放平台 key **都是 MiniMax**，但是**两套独立的账**
#:       （订阅额度 vs 账户余额）—— 开放平台 402 不影响套餐订阅继续用。
#:       同一把 key 的两条协议（环0 Anthropic / 环2 OpenAI）= **同一个池**，
#:       互为协议冗余（一个端点 500 时另一个还能走），但**不构成额度冗余**。
POOL_CP_SUBSCRIPTION = 'cp-subscription'      # 套餐 API key（环0 / 环2 同一把）
POOL_CODE_SUB = 'code-subscription'           # Code 订阅 OAuth
POOL_KIMI_MONTHLY = 'kimi-monthly-quota'      # kimi 月度额度
POOL_MINIMAX_OPEN = 'minimax-open-balance'    # 开放平台账户余额
#: ⚠️ 智谱额度池（`zhipu-resource-pack`）**已随智谱环一起摘除**（2026-10-26）。
#:    智谱资源包现在只服务知识库 embedding，不在本模块的额度口径里。

#: 文本模型默认输出上限（下游会覆盖）
DEFAULT_MAX_TOKENS = 2000


# ───────────────────────── 凭据读取 ─────────────────────────

def env_api_key(name: str) -> str:
    """从项目根 `.env` 读 key（绝对路径，避开 CWD 依赖）。

    ⚠️ 2026-10-21：密钥一律只进 `.env`（已 gitignore，600 权限），
    代码里只读不算 —— 与 AGENTS.md §7 密钥管理铁律配套。
    """
    env_path = Path(__file__).resolve().parent.parent / '.env'
    if not env_path.exists():
        env_path = Path.cwd() / '.env'
    try:
        with open(env_path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line.startswith(name + '='):
                    return line.split('=', 1)[1].strip().strip('"\'')
    except Exception:
        pass
    return ''


def openclaw_api_key(provider: str) -> str:
    """从 OpenClaw 拿 provider 的**真** API key。

    ⚠️ 2026-10-21 修复：`openclaw.json` 里 `models.providers.<name>.apiKey`
    是**引用形式** `{'source': 'store', 'provider': 'default', 'id': 'MODEL_APIKEY_XXX'}`
    —— 不是密钥本身。真值在 `~/.openclaw/agents/<agent>/agent/models.json` 里。
    老代码直接把引用 dict 当 key 用（`if km.get('apiKey')` 对非空 dict 恒真），
    实际发出去的是 `Bearer {'source': 'store', ...}` → 必然 401，
    **降级链的 kimi / minimax 环从来没真正工作过**。

    查找顺序：
      1. 各 agent 的 `models.json`（真 key 落盘处）—— 逐个 agent 找
      2. `openclaw.json` 里如果直接就是字符串（旧版本 / 手工配置）也认
      3. 都是引用形式 → 返回空串（跳过该 provider），由调用方记日志
    """
    home = Path.home() / '.openclaw'
    # openclaw.json 与 models.json 的 provider 命名不一致，需别名映射：
    #   openclaw.json: 'kimi' → models.json: 'kimi-code'
    aliases = {'kimi': ('kimi', 'kimi-code')}
    names = aliases.get(provider, (provider,))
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
    try:
        with open(home / 'openclaw.json', encoding='utf-8') as f:
            cfg = json.load(f)
        pcfg = (cfg.get('models', {}).get('providers', {}) or {}).get(provider) or {}
        key = pcfg.get('apiKey')
        if isinstance(key, str) and key and not key.startswith('{'):
            return key
    except Exception:
        pass
    return ''


def code_sub_token() -> str:
    """取 MiniMax Code 订阅的 OAuth accessToken（**每次调用实时读盘，绝不缓存**）。

    ★ 薄壳：真正的实现已收敛到 `code_sub_credential.code_sub_token`
      （仓库根，单一事实来源 —— 代理 ProviderChain 也要用同一份）。
      本薄壳**运行时读本模块的 `CODE_SUB_AUTH_DIR`**，
      以保住「monkeypatch `llm_channels.CODE_SUB_AUTH_DIR` 即换凭据盘」的既有契约。

    ⚠️ 为什么不能缓存：token 是 30 分钟量级的短期凭据，Code 桌面端会自行
    续期并**重写 auth.json**（旧 token 随之作废）。缓存下来的 token 会在
    下一次调用时变成 401 —— 表现是「刚开始还能用、跑一会儿就全灭」，
    排查时极容易误判成「额度又没了」。
    """
    return _code_sub_token_impl(CODE_SUB_AUTH_DIR)


# ───────────────────────── 环构造 ─────────────────────────

def text_rings(requested_model: str = '') -> list:
    """文字链路降级环（问答 / 选品结论 / 报告摘要**共用**）。

    每环字段：
      protocol : 'openai'    → POST {base}/chat/completions
                 'anthropic' → POST {base}/messages
      base/key/model/temp    : 通道参数
      auth     : 'x-api-key'（套餐 API key）/ 'bearer'（Code OAuth token）
      refresh  : 是否允许 401 后重读凭据重试（仅 Code 通道为 True）
      max_tokens : 该环的输出上限（下游可覆盖）
      label    : 人类可读名（探针 / 日志用）
    """
    rings = []
    requested = (requested_model or '').strip()

    # ---- 环 0：套餐 API（Anthropic 协议）—— 长期凭据，最快 ----
    cp_key = env_api_key('MINIMAX_CP_API_KEY')
    if cp_key:
        model = requested if requested in CP_MODELS else CP_DEFAULT_MODEL
        rings.append({'protocol': 'anthropic', 'base': CP_ANTHROPIC_BASE, 'key': cp_key,
                      'model': model, 'temp': 1.0, 'models': CP_MODELS,
                      'auth': 'x-api-key', 'refresh': False,
                      'vendor': VENDOR_MINIMAX,
                      'pool': POOL_CP_SUBSCRIPTION,
                      'max_tokens': DEFAULT_MAX_TOKENS, 'label': 'minimax-cp-anthropic'})
    else:
        _warn('文字链 套餐 API: .env 无 MINIMAX_CP_API_KEY → 该环跳过')

    # ---- 环 1：Code 订阅 OAuth（= 贾维斯自己）—— 套餐 key 失效时的备份 ----
    token = code_sub_token()
    if token:
        model = requested if requested in CODE_SUB_MODELS else CODE_SUB_DEFAULT_MODEL
        rings.append({'protocol': 'anthropic', 'base': CODE_SUB_BASE, 'key': token,
                      'model': model, 'temp': 1.0, 'models': CODE_SUB_MODELS,
                      'auth': 'bearer', 'refresh': True,
                      'vendor': VENDOR_MINIMAX,
                      'pool': POOL_CODE_SUB,
                      'max_tokens': DEFAULT_MAX_TOKENS, 'label': 'code-sub'})
    else:
        _warn('文字链 Code 订阅通道: 无有效 accessToken'
              '（Code 桌面端未登录 / 凭据已过期）→ 该环跳过')

    # ---- 环 2：套餐 key 走 OpenAI 协议（协议冗余）----
    if cp_key:
        rings.append({'protocol': 'openai', 'base': CP_OPENAI_BASE, 'key': cp_key,
                      'model': CP_DEFAULT_MODEL, 'temp': 1.0, 'models': CP_MODELS,
                      'auth': 'bearer', 'refresh': False,
                      'vendor': VENDOR_MINIMAX,
                      'pool': POOL_CP_SUBSCRIPTION,
                      'max_tokens': DEFAULT_MAX_TOKENS, 'label': 'minimax-cp-openai'})
    else:
        _warn('文字链 套餐 API(OpenAI 协议冗余环): 无 key → 该环跳过')

    # ---- 环 3+：minimax 开放平台 + kimi（kimi 默认关：额度留给开发，排最末）----
    #
    # ⚠️ 2026-10-26：原来的环 3/4（智谱 GLM）**已摘除** —— 老大拍板
    #   智谱资源包只做知识库 embedding，不拿来做 LLM 对话。
    # ★★ 2026-10-27 19:2x 环序调整（老大拍板）：kimi 从「环3」挪到**所有 minimax 环之后**
    #   且默认整环关闭（DAREN_USE_KIMI=1 才放行）——kimi 月度额度是开发资源，
    #   运行时（飞书聊天/浏览器抓数分析）不允许烧它。开放平台仍 402 波动，
    #   ⇒ 此刻谁活着跑 `probe_llm_channels.py`。
    try:
        mmkey = env_api_key('MINIMAX_API_KEY') or openclaw_api_key('minimax')
        if mmkey:
            for m in ('MiniMax-M3.1-Flash-Preview', 'MiniMax-M3'):
                rings.append({'protocol': 'openai', 'base': CP_OPENAI_BASE, 'key': mmkey,
                              'model': m, 'temp': 1.0, 'models': VISION_MODELS,
                              'auth': 'bearer', 'refresh': False,
                              'vendor': VENDOR_MINIMAX,
                              'pool': POOL_MINIMAX_OPEN,
                              'max_tokens': DEFAULT_MAX_TOKENS, 'label': 'minimax-open'})
        else:
            _warn('文字链 minimax 开放平台无可用 key → 该环跳过')
        if _kimi_enabled():
            kbase, kkey = _kimi_channel()
            if kkey:
                rings.append({'protocol': 'openai', 'base': kbase, 'key': kkey,
                              'model': 'moonshot-v1-32k', 'temp': 1.0,
                              'models': ('moonshot-v1-32k',), 'auth': 'bearer', 'refresh': False,
                              'vendor': VENDOR_KIMI,
                              'pool': POOL_KIMI_MONTHLY,
                              'max_tokens': DEFAULT_MAX_TOKENS, 'label': 'kimi'})
            else:
                _warn('文字链 kimi 无可用 key → 该环跳过')
        else:
            _warn('文字链 kimi 环被 DAREN_USE_KIMI 关闭（kimi 额度留给开发，运行时不走）')
    except Exception as e:                                    # noqa: BLE001
        _warn(f'文字链 openclaw 配置读取失败: {e}')
    return rings


def vision_rings() -> list:
    """识图链路降级环（要能读图的模型）。

    ⚠️ 识图的**探针判据**与文字链不同：一张 1×1 像素图里没有商品，
    模型**诚实返回空字段**是**正确行为**（「不编造」原则），
    不是通道死亡 —— 探针必须能区分二者，否则会误报「识图链全灭」。
    """
    rings = []
    cp_key = env_api_key('MINIMAX_CP_API_KEY')
    if cp_key:
        rings.append({'protocol': 'openai', 'base': CP_OPENAI_BASE, 'key': cp_key,
                      'model': CP_DEFAULT_MODEL, 'temp': 1.0,
                      'vendor': VENDOR_MINIMAX,
                      'pool': POOL_CP_SUBSCRIPTION,
                      'max_tokens': 1500, 'label': 'minimax-cp'})
    else:
        _warn('识图链 套餐 API: .env 无 MINIMAX_CP_API_KEY → 该环跳过')

    # ---- 环 0.5：Code 订阅 OAuth（Anthropic 协议）—— 2026-12-06 实锤可识图 ----
    # ★ 璐妈妈重放案：minimax 开放平台 402 欠费 + kimi 429 双灭时，唯一活环。
    #   旧结论「529 不读图」（10-22）已失效——当时探针认证头用错（x-api-key，
    #   正解 Authorization: Bearer）。
    try:
        cstok = code_sub_token()
        if cstok:
            rings.append({'protocol': 'anthropic', 'base': CODE_SUB_BASE, 'key': cstok,
                          'model': CODE_SUB_DEFAULT_MODEL, 'temp': 1.0,
                          'auth': 'bearer', 'refresh': True,
                          'vendor': VENDOR_MINIMAX,
                          'pool': POOL_CODE_SUB,
                          'max_tokens': 1500, 'label': 'code-sub'})
        else:
            _warn('识图链 Code 订阅: 无有效 accessToken → 该环跳过')
    except Exception as e:                                    # noqa: BLE001
        _warn(f'识图链 Code 订阅凭据读取失败: {e}')

    # ⚠️ 2026-10-26：原来的智谱 glm-4v-flash 识图环**已摘除**
    #   （老大拍板：智谱资源包只做知识库 embedding，不拿来做 LLM 对话）。
    #   ⇒ 识图链**独立服务商数 = 1（MiniMax）**，与文字链同口径。
    #   ⇒ 服务端视觉 QA 的 witness OCR 仍用智谱，但那是**校验**不是对话，
    #     配置源独立（`settings.visionQA`），见 `solobrave-server.py::_vision_qa_cfg`。

    try:
        mmkey = env_api_key('MINIMAX_API_KEY') or openclaw_api_key('minimax')
        if mmkey:
            for m in ('MiniMax-M3.1-Flash-Preview', 'MiniMax-M3'):
                rings.append({'protocol': 'openai', 'base': CP_OPENAI_BASE, 'key': mmkey,
                              'model': m, 'temp': 1.0,
                              'vendor': VENDOR_MINIMAX,
                              'pool': POOL_MINIMAX_OPEN,
                              'max_tokens': 1500, 'label': 'minimax-open'})
        else:
            _warn('识图链 minimax 开放平台无可用 key → 该环跳过')
        # ★ kimi 排最末且默认关（额度留给开发，见 _kimi_enabled）
        if _kimi_enabled():
            kbase, kkey = _kimi_channel()
            if kkey:
                rings.append({'protocol': 'openai', 'base': kbase, 'key': kkey,
                              'model': 'moonshot-v1-8k-vision-preview', 'temp': 1.0,
                              'vendor': VENDOR_KIMI,
                              'pool': POOL_KIMI_MONTHLY,
                              'max_tokens': 1500, 'label': 'kimi'})
            else:
                _warn('识图链 kimi 无可用 key → 该环跳过')
        else:
            _warn('识图链 kimi 环被 DAREN_USE_KIMI 关闭（kimi 额度留给开发，运行时不走）')
    except Exception as e:                                    # noqa: BLE001
        _warn(f'识图链 openclaw 配置读取失败: {e}')
    return rings


def _kimi_channel():
    """kimi 的 (base, key)。base 从 openclaw.json 读，key 从 key store 读真值。"""
    try:
        with open(Path.home() / '.openclaw' / 'openclaw.json', encoding='utf-8') as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    km = (cfg.get('models', {}).get('providers', {}) or {}).get('kimi') or {}
    base = (km.get('baseUrl') or 'https://api.kimi.com/coding').rstrip('/')
    if not base.endswith('/v1'):
        base += '/v1'
    return base, openclaw_api_key('kimi')


def _warn(msg: str) -> None:
    """环构造期的跳过告警（走 stderr，不依赖调用方的 logger 配置）。"""
    try:
        import sys
        print(f'[llm_channels][warn] {msg}', file=sys.stderr)
    except Exception:                                         # noqa: BLE001
        pass


# ───────────────────────── 调用 ─────────────────────────

def _check_body(data: dict, model: str) -> None:
    """**HTTP 200 ≠ 成功**：MiniMax 会在 body 里塞 `base_resp.status_code`。"""
    bresp = data.get('base_resp') or {}
    if bresp.get('status_code'):
        raise RuntimeError(f'{model} {bresp.get("status_msg") or bresp.get("status_code")}')


def _record(ring: dict, mode: str, ok: bool, latency_ms: int,
            err: str = '', prompt_chars: int = 0, max_tokens: int = 0) -> None:
    """统一埋点出口（旁路：record_call 内部已 try/except 吞异常）。"""
    llm_usage.record_call(
        site=llm_usage.current_site(), mode=mode, ring=ring, ok=ok,
        latency_ms=latency_ms, err=err, prompt_chars=prompt_chars,
        max_tokens=max_tokens)


def _messages_chars(messages: list) -> int:
    """多消息形态的总提示长度（token 数拿不到，作消耗代理）。"""
    total = 0
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        content = m.get('content', '')
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict):
                    total += len(str(blk.get('text', '') or ''))
    return total


def call_anthropic(ring: dict, prompt: str, max_tokens: int = 0) -> str:
    """Anthropic 协议环：POST {base}/messages（带消耗埋点的公开包装）。

    ⚠️ 401 特判：token 是 30 分钟量级的短期凭据，读盘到发请求之间可能刚好过期
    （Code 桌面端续期后重写 auth.json）→ 401 时**重读一次凭据再重试**，
    而不是直接判定该环失败。
    """
    limit = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    t0 = time.monotonic()
    try:
        out = _call_anthropic_raw(ring, prompt, max_tokens)
        _record(ring, 'prompt', True, int((time.monotonic() - t0) * 1000),
                prompt_chars=len(prompt or ''), max_tokens=limit)
        return out
    except Exception as e:
        _record(ring, 'prompt', False, int((time.monotonic() - t0) * 1000),
                err=str(e), prompt_chars=len(prompt or ''), max_tokens=limit)
        raise


def _call_anthropic_raw(ring: dict, prompt: str, max_tokens: int = 0) -> str:
    """Anthropic 协议环：POST {base}/messages。

    ⚠️ 401 特判：token 是 30 分钟量级的短期凭据，读盘到发请求之间可能刚好过期
    （Code 桌面端续期后重写 auth.json）→ 401 时**重读一次凭据再重试**，
    而不是直接判定该环失败。
    """
    key = ring['key']
    limit = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    for attempt in (1, 2):
        try:
            return _anthropic_messages(
                ring['base'], key, ring['model'], ring.get('temp', 1.0), prompt,
                auth=ring.get('auth', 'bearer'), max_tokens=limit)
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1 and ring.get('refresh'):
                fresh = code_sub_token()
                if fresh and fresh != key:
                    key = fresh
                    continue
            raise


def _anthropic_messages(base: str, key: str, model: str, temp: float,
                        prompt: str, auth: str = 'bearer',
                        max_tokens: int = DEFAULT_MAX_TOKENS) -> str:
    """Anthropic /messages 单次调用。

    `auth` 两种形态（**实测两种都通，但不能靠猜**）：
      'x-api-key' → 头 `x-api-key: <key>`（Anthropic 规范形态，套餐 API key 用这个）
      'bearer'    → 头 `Authorization: Bearer <key>`（Code OAuth token 用这个）
    """
    headers = {'Content-Type': 'application/json', 'anthropic-version': '2023-06-01'}
    if auth == 'x-api-key':
        headers['x-api-key'] = key
    else:
        headers['Authorization'] = f'Bearer {key}'
    req = urllib.request.Request(
        base.rstrip('/') + '/messages',
        data=json.dumps({
            'model': model,
            'messages': [{'role': 'user', 'content': prompt[:15000]}],
            'temperature': temp,
            'max_tokens': max_tokens,
        }).encode('utf-8'),
        headers=headers,
        method='POST')
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode())
    # 同款「HTTP 200 ≠ 成功」：Code 通道成功时 base_resp.status_code=0（falsy）,
    # 非 0 才是真错误 → 用 truthy 判断，不能写成 `!= 0`。
    _check_body(data, model)
    parts = []
    for blk in (data.get('content') or []):
        # 只取 type=='text' —— 推理模型可能回 thinking 块，不该混进正文
        if isinstance(blk, dict) and blk.get('type') == 'text':
            parts.append(blk.get('text') or '')
    return strip_think(''.join(parts).strip())


def call_openai(ring: dict, prompt: str, max_tokens: int = 0) -> str:
    """OpenAI 协议环：POST {base}/chat/completions（带消耗埋点的公开包装）。"""
    limit = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    t0 = time.monotonic()
    try:
        out = _call_openai_raw(ring, prompt, max_tokens)
        _record(ring, 'prompt', True, int((time.monotonic() - t0) * 1000),
                prompt_chars=len(prompt or ''), max_tokens=limit)
        return out
    except Exception as e:
        _record(ring, 'prompt', False, int((time.monotonic() - t0) * 1000),
                err=str(e), prompt_chars=len(prompt or ''), max_tokens=limit)
        raise


def _call_openai_raw(ring: dict, prompt: str, max_tokens: int = 0) -> str:
    """OpenAI 协议环：POST {base}/chat/completions。"""
    req = urllib.request.Request(
        ring['base'].rstrip('/') + '/chat/completions',
        data=json.dumps({
            'model': ring['model'],
            'messages': [{'role': 'user', 'content': prompt[:15000]}],
            'temperature': ring.get('temp', 1.0),
            'max_tokens': max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS,
        }).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': f"Bearer {ring['key']}"},
        method='POST')
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode())
    # ⚠️ 2026-10-21：部分厂商（如 MiniMax）会用「HTTP 200 + body 里塞错误」的方式
    #   返回失败（base_resp.status_code=1008 insufficient balance），
    #   只看 HTTP 状态码会把它当成成功 → 必须查响应体里的真实错误。
    _check_body(data, ring['model'])
    raw = (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''
    return strip_think(raw)


def call_ring(ring: dict, prompt: str, max_tokens: int = 0) -> str:
    """按环的 protocol 分派到对应协议的调用器。"""
    if ring.get('protocol') == 'anthropic':
        return call_anthropic(ring, prompt, max_tokens)
    return call_openai(ring, prompt, max_tokens)


# ───────────────── 多消息（system + user）版本 ─────────────────
#
# `buyin_worker` 的采集 / 摘要链用**多消息**形态（system 提示词 + user 载荷），
# 而上面的 `call_*` 是**单 prompt** 形态（问答链用）。
# 两边共用同一份环 → 必须在这里把多消息形态也统一掉，
# 否则 buyin_worker 就得自己再写一份环（= 同源同 bug 复发）。

def call_openai_messages(ring: dict, messages: list, max_tokens: int = 0,
                          temperature: float = None, timeout: int = 120) -> str:
    """OpenAI 协议 + 多消息（system/user）（带消耗埋点的公开包装）。"""
    mt = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    chars = _messages_chars(messages)
    t0 = time.monotonic()
    try:
        out = _call_openai_messages_raw(ring, messages, max_tokens, temperature, timeout)
        _record(ring, 'messages', True, int((time.monotonic() - t0) * 1000),
                prompt_chars=chars, max_tokens=mt)
        return out
    except Exception as e:
        _record(ring, 'messages', False, int((time.monotonic() - t0) * 1000),
                err=str(e), prompt_chars=chars, max_tokens=mt)
        raise


def _call_openai_messages_raw(ring: dict, messages: list, max_tokens: int = 0,
                              temperature: float = None, timeout: int = 120) -> str:
    """OpenAI 协议 + 多消息（system/user）。"""
    mt = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    tmp = _resolve_temp(ring, temperature)
    req = urllib.request.Request(
        ring['base'].rstrip('/') + '/chat/completions',
        data=json.dumps({
            'model': ring['model'],
            'messages': messages,
            'temperature': tmp,
            'max_tokens': mt,
        }).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': f"Bearer {ring['key']}"},
        method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'{ring["model"]} http {e.code}: {e.read()[:300]}')
    except Exception as e:
        raise RuntimeError(f'{ring["model"]} request failed: {e}')
    _check_body(data, ring['model'])
    raw = (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''
    return strip_think(raw)


def call_anthropic_messages(ring: dict, messages: list, max_tokens: int = 0,
                            temperature: float = None, timeout: int = 120) -> str:
    """Anthropic 协议 + 多消息（system/user）（带消耗埋点的公开包装）。

    ⚠️ Anthropic 协议与 OpenAI 协议的**结构差异**：system 不是 messages 里的一
    条，而是**顶层独立字段** —— 直接把 OpenAI 形态的 messages 塞进 /messages
    会丢掉 system 提示词（表现为「模型不知道要干什么」）。

    ⚠️ 401 特判：Code 订阅 token 是 30 分钟量级短期凭据，读盘到发请求之间可能
    刚好过期 → 401 时**重读一次凭据再重试**，而不是直接判定该环失败。
    """
    mt = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    chars = _messages_chars(messages)
    t0 = time.monotonic()
    try:
        out = _call_anthropic_messages_raw(ring, messages, max_tokens, temperature, timeout)
        _record(ring, 'messages', True, int((time.monotonic() - t0) * 1000),
                prompt_chars=chars, max_tokens=mt)
        return out
    except Exception as e:
        _record(ring, 'messages', False, int((time.monotonic() - t0) * 1000),
                err=str(e), prompt_chars=chars, max_tokens=mt)
        raise


def _call_anthropic_messages_raw(ring: dict, messages: list, max_tokens: int = 0,
                                 temperature: float = None, timeout: int = 120) -> str:
    """Anthropic 协议 + 多消息（system/user）。

    ⚠️ Anthropic 协议与 OpenAI 协议的**结构差异**：system 不是 messages 里的一
    条，而是**顶层独立字段** —— 直接把 OpenAI 形态的 messages 塞进 /messages
    会丢掉 system 提示词（表现为「模型不知道要干什么」）。

    ⚠️ 401 特判：Code 订阅 token 是 30 分钟量级短期凭据，读盘到发请求之间可能
    刚好过期 → 401 时**重读一次凭据再重试**，而不是直接判定该环失败。
    """
    system, convo = _split_system(messages)
    mt = max_tokens or ring.get('max_tokens') or DEFAULT_MAX_TOKENS
    tmp = _resolve_temp(ring, temperature)
    key = ring['key']
    for attempt in (1, 2):
        headers = {'Content-Type': 'application/json',
                   'anthropic-version': '2023-06-01'}
        if ring.get('auth') == 'x-api-key':
            headers['x-api-key'] = key
        else:
            headers['Authorization'] = f'Bearer {key}'
        body = {
            'model': ring['model'],
            'messages': convo,
            'temperature': tmp,
            'max_tokens': mt,
        }
        if system:
            body['system'] = system
        req = urllib.request.Request(
            ring['base'].rstrip('/') + '/messages',
            data=json.dumps(body).encode('utf-8'),
            headers=headers,
            method='POST')
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1 and ring.get('refresh'):
                fresh = code_sub_token()
                if fresh and fresh != key:
                    key = fresh
                    continue
            raise RuntimeError(f'{ring["model"]} http {e.code}: {e.read()[:300]}')
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f'{ring["model"]} request failed: {e}')
        break
    _check_body(data, ring['model'])
    parts = []
    for blk in (data.get('content') or []):
        # 只取 type=='text' —— 推理模型可能回 thinking 块，不该混进正文
        if isinstance(blk, dict) and blk.get('type') == 'text':
            parts.append(blk.get('text') or '')
    return strip_think(''.join(parts).strip())


def call_ring_messages(ring: dict, messages: list, max_tokens: int = 0,
                       temperature: float = None, timeout: int = 120) -> str:
    """按环的 protocol 分派**多消息**调用（采集 / 摘要链用）。"""
    if ring.get('protocol') == 'anthropic':
        return call_anthropic_messages(ring, messages, max_tokens, temperature, timeout)
    return call_openai_messages(ring, messages, max_tokens, temperature, timeout)


def _split_system(messages: list):
    """把 OpenAI 形态的 messages 拆成 (system 文本, Anthropic 形态 messages)。"""
    system_parts = []
    convo = []
    for m in (messages or []):
        role = m.get('role')
        content = m.get('content') or ''
        if role == 'system':
            system_parts.append(content)
        elif role in ('user', 'assistant'):
            convo.append({'role': role, 'content': content})
    if not convo:
        # 没有 user 消息 → Anthropic 会直接拒；补一条空的避免整环白跑
        convo = [{'role': 'user', 'content': ''}]
    return '\n\n'.join(p for p in system_parts if p), convo


def _resolve_temp(ring: dict, temperature):
    """温度决策：kimi/moonshot coding 端点强制 temp=1.0，其余尊重传入值。

    ⚠️ 出结论类任务必须低温求可复现（temp=1.0 时同义输入会在
    「能带 / 慎带」之间飘 → 同一个商品给用户两个答案）。
    """
    if temperature is None:
        return ring.get('temp', 1.0)
    if 'moonshot' in (ring.get('model') or ''):
        return 1.0
    return temperature

