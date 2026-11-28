# P0-1 字段可信度盘点表 v1（2026-11-29 00:5x 生成）

> 协调边代施工 P0 第一子项「质量标记体系」的第一交付。**只读产物**：纯 SQL/规则引擎生成，零 schema 变更、零生产代码改动、零库值改动。全矩阵见同名 CSV。

## 四档定义与判定规则（v1，宁空勿假）

| 档 | 含义 | 判定 |
|---|---|---|
| 实测 | 有直接平台读取证据 | H=人工核验（璐妈妈案）；douyin_id=at_strip 句柄实取；扫描档案键覆盖（sale_d30 等）；班窗内触碰（11-18~11-28 的 09:00-11:00/13:00-15:30/17:00-19:30，剔除 11-23/24 批量日） |
| 估算 | 推断/回填值，非账号直读 | douyin_id_source=name_search_*（按名回搜）；category_followers_backfilled（名搜回填类目/粉丝） |
| 过期 | 有值但无来源记录，无法担保时效 | 有值，以上证据均无 |
| 空 | 空/哨兵零 | NULL/空串/0 |
| 野值 | 非法写入（写入闸守卫目标） | level ∉ {1-5, L1-L5, LV1-LV5} |

**已知口径局限（如实声明）**：updated_at 是行级时间戳，11-23（54 行）/11-24（90 行）两次批量事件使其不能当字段级新鲜度；本表用 remark 档案键 + 班窗做代理证据，偏保守——存疑一律降档。

## 总览：行级证据类分布

| 行证据类 | 行数 |
|---|---|
| N名搜回填标记 | 125 |
| A扫描档案+班窗 | 89 |
| A扫描档案 | 28 |
| 旧存量 | 13 |
| W班窗触碰 | 9 |
| H人工核验 | 1 |

## 字段 × 档位汇总（265 行）

| 字段 | 实测 | 估算 | 过期 | 空 | 野值 | 有值率 |
|---|---|---|---|---|---|---|
| douyin_id | 136 | 114 | 13 | 2 | 0 | 99.2% |
| category | 127 | 71 | 47 | 20 | 0 | 92.5% |
| main_category | 46 | 0 | 5 | 214 | 0 | 19.2% |
| followers | 127 | 79 | 57 | 2 | 0 | 99.2% |
| monthly_settlement | 46 | 0 | 1 | 218 | 0 | 17.7% |
| average_price | 100 | 0 | 165 | 0 | 0 | 100.0% |
| rating_score | 100 | 0 | 165 | 0 | 0 | 100.0% |
| fulfillment_score | 100 | 0 | 165 | 0 | 0 | 100.0% |
| total_gmv | 100 | 0 | 165 | 0 | 0 | 100.0% |
| video_gpm | 100 | 0 | 165 | 0 | 0 | 100.0% |
| live_gpm | 100 | 0 | 165 | 0 | 0 | 100.0% |
| total_products | 2 | 0 | 29 | 234 | 0 | 11.7% |
| total_shops | 2 | 0 | 30 | 233 | 0 | 12.1% |
| level | 116 | 0 | 18 | 127 | 4 | 52.1% |

## 关键发现

1. **level 野值 4 行**（非此前口述的 149——其中 145 是空串/LV 形态误计，已纠正）：`洁洁爱户外`(lv=野值)、`小陈爱吃吃`(lv=野值)、`夏玮玮小仙`(lv=野值)、`老孟大表妹（九筒直播号）`(lv=野值)。level 有值率仅 52.1%（138/265），且全部无逐字段来源记录。→ **写入闸断言：level 只允许 {1-5,L1-L5,LV1-LV5}，非法值直接拒写**，本单守卫。
2. **douyin_id 按名回搜占 114 行**（43.0%）——账号换绑/撞名即错（璐妈妈案同款机制），仅 136 行有实取/直读证据，13 行无来源。3 秒测试的「身份格」不能无条件信。
3. **月结算有值率 17.7%**（46 实测-区间档 / 1 过期 / 218 空）——参照系单（dq_fa6bf1cd6947）要的「结算中值」只有实测档可用；过期档必须 P0-2 重采后再换算。
4. **过期档是最大暗区**：average_price/rating_score/fulfillment_score/video_gpm 等字段的「有值」行大部分落在过期档（无来源记录），3 秒测试应把过期档当「未知」渲染，不当真值。
5. **OCR 视频档案（13 行）**证明账号页被真读过，但档案键不含粉丝/类目/GPM，v1 不据此升级这些字段——P0-2 采集模板重定义时把「档案键 ⊆ 字段键」列为硬要求。

## 重采优先级 Top 20（关键字段的空+过期+野值计数）

| # | id | name | 空过期 | 估算 | 关键字段档位 |
|---|---|---|---|---|---|
| 1 | tal_1786077969375_3c0d3f | 大丸子【囍事来】 | 5 | 0 | followers:过期, category:过期, monthly_settlement:过期, average_price:过期, douyin_id:过期 |
| 2 | tal_1786787815919_a1f0bd | 小韩睡了吗 | 5 | 0 | followers:空, category:过期, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 3 | tal_1787814190200_6f57f0 | 小晴姑姑 | 5 | 0 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 4 | tal_1791654162020_bffb31 | 刘雪婷的朋友圈！ | 5 | 0 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 5 | tal_1791704553248_c76658 | 七公举 | 5 | 0 | followers:过期, category:空, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 6 | tal_1791968933211_279ddb | 洁洁爱户外 | 5 | 0 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 7 | tal_1792141467828_d231f6 | 萌萌超会买 | 5 | 0 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 8 | tal_1792661208914_43260d | 一百 | 5 | 0 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 9 | tal_1793111296985_cf5cee | 豆鲨包 | 5 | 0 | followers:过期, category:空, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 10 | tal_1793172073857_f83445 | 辣椰糖 | 5 | 0 | followers:过期, category:空, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 11 | tal_1793279584255_5d0cb9 | 小陈爱吃吃 | 5 | 0 | followers:过期, category:空, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 12 | tal_1793944416317_ba2a56 | CO师傅 | 5 | 0 | followers:过期, category:空, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 13 | tal_1787812620147_39495f | 王嘻嘻 | 5 | 0 | followers:过期, category:空, monthly_settlement:空, average_price:过期, douyin_id:过期 |
| 14 | tal_1787049033543_a1fd76 | 仙女不是先生 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |
| 15 | tal_1787133092911_a2e87a | 嘻嘻宝藏屋 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |
| 16 | tal_1787206498347_6ea19d | 七月姐姐 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |
| 17 | tal_1787466674728_1c608a | 雯清子呀 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |
| 18 | tal_1787488017953_ae4823 | 方脸小妹 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |
| 19 | tal_1787632588704_2d1d56 | 赵西瓜 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |
| 20 | tal_1787906316258_e40096 | 小钢牙阡阡 | 4 | 1 | followers:过期, category:过期, monthly_settlement:空, average_price:过期, douyin_id:估算 |

## 对 P0-1 标记体系的落地含义

1. 标记最小集：`{field: {tier, source, at}}` 逐字段来源 JSON（仿现有 remark 档案键），写入时强制填 source，缺 source 的新写入拒收（守卫一）。
2. level 白名单闸（守卫二，本单断言）：写入值 ∉ 白名单即 400 + 测试红。
3. 3 秒测试口径：实测=实心渲染、估算=灰底标「推断」、过期=「待核」角标、空=「未采集」——展示层翻译，不动库值（11-16 同款教训）。
4. 本表即 P0-1 的基线快照：标记体系上线后重跑本脚本，四档迁移数 = 体系有效性度量。
