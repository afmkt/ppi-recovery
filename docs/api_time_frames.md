# sleep_status / recovery_status 字段时间口径说明

> 更新：2026-12-24。本文档描述 `GET /devices/{address}/sleep_status` 与
> `GET /devices/{address}/recovery_status`（含嵌套 `structure` 及
> `GET /devices/{address}/recovery_structure`）每个字段所覆盖的时间段，
> 并给出设计文档依据。实现锚点见 `src/newboom/boom/nights.py`。

## 0. 总设计：一个夜次，一个时间段

**夜次 N 的定义**：N = 该夜的主 `Sleep` 记录（同一夜次多条记录时取总睡眠
最长的一条，白天小睡不得遮蔽主睡眠）。由该记录导出：

- 睡眠区间 `[bed, wake]`：`bed = Sleep.time − sleepOnsetTime`，
  `wake = Sleep.time − awakeTime`。`Sleep.time` 为事件结算时刻（设备在
  醒来后上传）。依据：`docs/new-interface-1.md` §2 —— 「`time`：事件结算
  时刻（设备时钟）」「`sleepOnsetTime`：入睡时刻，距 `time` 的秒数」
  「`awakeTime`：醒来时刻，距 `time` 的秒数」。
- 夜次键 D：**最终起床日期**（`Sleep.night_date` = wake-date，cross-day-update.docx §5
  「睡眠数据归属于最终起床的日期」）。与恢复评分阶段写 `DailySummary` 行所用键一致，
  也与负荷日（load day）标签一致：以 D 日清晨起床结束的那段睡眠归属 D，其起床时刻
  同时开启负荷日 D（§2）。候选记录仍按结算窗口匹配（wake ≤ settle，窗口
  `[D 00:00, D+2 00:00)`），但键为起床日而非结算时刻的 08:00 折叠。
- 08:00（`NIGHT_START_HOUR`）仍是**备用**负荷日界（§3：无法判断起床时间时按 08:00
  重新累计；夜班用户可经 `Device.fallback_wake_hour` 自设），并有实测佐证：
  `tools/detect_counter_resets.py` 在活体数据上检出 PPI
  steps/calorie 累计值每个设备日仅翻转一次，翻转时刻 08:00（2026-12-23，
  steps 14079→0，calorie 1408→0），且午夜不翻转。设备日计数器窗口仍按 08:00
  固件日界读取（见 `boom/load.py` steps/calories 注释）；负荷日的真实分界则由
  `newboom/dayboundary.py` 按起床时间动态解析（wake → 手动确认 → 08:00 备用）。

**两个 API 的默认目标 = 最新已结算夜次**（最近一条有效 `Sleep` 记录所在
夜次），`date=` 参数按夜次键选择。`sleep_status` 与 `recovery_status`
共用 `nights.resolve_target()`，因此两张卡片在任何时刻描述同一个夜次。

**为什么这样设计**：

1. 恢复分数本身就是单夜语义。`docs/recovery_status.docx`（即代码注释所引
   《BOOM 恢复分数计算说明》，下称"恢复说明"）§1：「经过昨晚的睡眠，身体
   当前的生理状态在多大程度上恢复到了个人平时的水平？」；§11 时间尺度表：
   「Recovery Score 恢复分数……**单日**」。
2. 无结算记录时不得臆断。恢复说明 §10：「记录中断，无法确定睡眠起止：
   睡眠时长未知时不出分。不得将设备离线时间当成少睡的时间。」进行中/未
   结算的"当天"正属于这种状态——因此默认目标必须是**已结算**夜次，而不是
   最新的 `DailySummary` 行（旧行为在 08:00 后翻转到进行中日，造成字段
   错位，见 §5 偏差 1）。
3. 各字段必须同期。活体回归（设备 C7:2C:06:26:6E:79，2026-12-23）：该
   人群主睡眠均在 08:00 后结算（就寝 00:00–04:00、醒来 06:00–12:00），
   睡眠区间跨越 08:00 日界，按 `WindowMetric.night_date` 取窗会把同一夜
   的窗口劈进两个日期桶——旧版卡片上分数描述昨夜、图表却画出醒来日白天。
   以 `Sleep` 记录为唯一锚点、窗口按与 `[bed, wake]` 的重叠选取后，分数
   与图表同期（选取规则与评分侧一致，见恢复说明 §4.1、§10）。

下文记号：**N** = 目标夜次；**D** = N 的夜次键日期；`[N−k, N]` = 以 N 为
终点的近 k+1 个**已结算**夜次。

## 1. recovery_status 字段

| 字段 | 时间段 | 说明 | 文档依据 |
|---|---|---|---|
| `score` | 单夜 N | 当晚生理恢复 vs 个人基线的综合分；`null` = 暂不评分，**不得显示为 0** | 恢复说明 §1；§8「若数据不足以评分，返回空值，不用 0 分代替」；§10「恢复分数与数据置信度分别输出」 |
| `band` | 单夜 N | §9 展示分档（90–100 恢复非常充分 / 75–89 恢复良好 / 60–74 恢复一般 / 40–59 恢复不足 / 0–39 恢复明显受限） | 恢复说明 §9「建议的产品展示分档」 |
| `baseScore` | 单夜 N | Sbase = 0.70×Sphys + 0.30×Sprocess | 恢复说明 §8「基础恢复分」 |
| `physScore` | 单夜 N（对比 28 夜基线） | 当晚睡眠区间内 HRV/心率与个人基线的偏差；窗口与实际睡眠部分重叠时按重叠秒数加权 | 恢复说明 §4；§4.1「若窗口与实际睡眠只部分重叠，则按重叠秒数加权」 |
| `processScore` | 单夜 N，仅睡眠区间内 | LF/HF 分布、恢复性占比、连续性 | 恢复说明 §5「以下均在实际睡眠区间内统计有效时间」 |
| `trendDelta` | 多夜：[D−7, D−1] 对比 [D−35, D−8]，**不含 N** | 连续多日生理趋势修正，clip 到 [−15, +5] | 恢复说明 §7「设 D 为本次起床日。短期窗口取 D−7 至 D−1，长期参考窗口取 D−35 至 D−8」「正式计算趋势时排除当晚」 |
| `kSleep` | 单夜 N | Ksleep = min(1, Tsleep÷Tneed)^0.8，Tsleep 为当晚总睡眠 | 恢复说明 §6.2 |
| `kDebt` | **前一夜**的缺口 D(t−1) | 当晚自身不足不在当晚重复扣分 | 恢复说明 §6.3「计算本次分数时使用截至前一晚的 Dt−1，避免把当晚不足重复扣分」 |
| `sleepDebtH` | 单夜 N 的**输出**，供下一夜使用 | 当晚更新后的累计缺口 D(t)（前瞻值，非当晚评分输入） | 恢复说明 §6.3 缺口链 D(t)=max(0, 0.70·D(t−1)+Tneed−Tsleep)；字段描述「当晚更新后、供次日使用」 |
| `tsleepH` | 单夜 N | 当晚实际睡眠总时长（light+deep+other），与 `sleep_status.sleepDuration` 同源同值 | 恢复说明 §6.2 Tsleep；new-interface-1.md §2 三段时长 |
| `sleepStart` | 单夜 N 的入睡时刻 | bedtime = 结算时刻 − sleepOnsetTime；该夜无已结算记录时 `null`（与 `structure.timeBase.recordStart` 的记录起点不同） | new-interface-1.md §2；恢复说明 §10「无法确定睡眠起止……不出分」 |
| `sleepTargetH` | 无时间段（个人常量） | Tneed，用户设定，默认 8h | 恢复说明 §6.1「初期由用户设定，成年用户未设置时暂按 8 小时计算」 |
| `timeCoverage` / `freqCoverage` | 单夜 N，睡眠区间交集 | 每 5 分钟窗只计中心 1 分钟，与该夜睡眠区间取交集累计秒数 ÷ 实际睡眠总秒数 | 恢复说明 §10「将这一分钟与实际睡眠区间取交集，时间重叠多少秒，就累计多少秒」「时域覆盖率 = …÷ 实际睡眠总秒数」 |
| `lowCoverage` | 单夜 N | 覆盖率落在 [70%, 90%) → true（仍计算但降置信度） | 恢复说明 §10 处理方式表「覆盖率 ≥ 70% 且低于 90%：仍参与计算，同时降低数据置信度」 |
| `baselineNights` | 28 夜基线窗 [D−28, D−1] | 基线窗内有逐夜原始值的夜数，不含 N | 恢复说明 §3「取此前 28 个自然日的合格记录，不含当晚」 |
| `confidence` | 基线成熟度（28 夜窗） | `null` = 积累期（1–6 夜，暂不评分）；`trial` = 试算（7–13 夜）；`formal` = 正式（≥14 夜） | 恢复说明 §3「新用户需要多少晚数据」分档表 |
| `structure` | 单夜 N 的 `[bed, wake]` 睡眠区间 | 夜间自主状态图表：LF/HF 曲线（原始 + 9 点居中中位数）、合并色带片段、`restorativeSleepMin` 汇总。窗口按与睡眠区间重叠选取（与评分同规则）。该夜无已结算记录或区间内无窗口 → `null` | docs/recovery_status_ui.pdf §04 统计边界原文：「采用输入夜间记录范围，无独立睡眠分期或清醒剔除。**若未来仅统计已确认睡眠的时段，需先与睡眠区间取交集并更新定义**」——本次变更即走此预留路径；恢复说明 §10「计算恢复分数时，取有效窗口与实际睡眠区间的交集，剔除明确清醒时段，再计算占比和连续性」 |
| `asOf` | 元数据 | 目标夜次的键日期（非数据时间段） | 现行卡片契约 |
| `stale` | 元数据 | 数据新鲜度（超过 `STALE_WINDOW_DAYS` 为 true），非数据时间段 | 现行卡片契约 |

`structure.restorativeSleepMin` 的解释限制（PDF §04）：「该名称是 BOOM 对
低 LF/HF 标签累计时间的产品定义，不能直接等同于深睡时长、实际恢复程度或
神经放电时长。」其数值口径为整段睡眠区间内的副交感主导片段累计（未舍入），
不变量 60 × parasympatheticH == Σ 片段 durationMin（PDF §04「计算与校验」）。

## 2. sleep_status 字段

| 字段 | 时间段 | 说明 | 文档依据 |
|---|---|---|---|
| `totalSleep` | 单夜 N | 与 `sleepProgress`、`sleepQuality` 同值（= healthStatus.sleep）；当前由该夜 `Sleep` 记录总时长归一化（0–100，8h 封顶）计算 | boom.v1.0.docx §3.1 字段表「总睡眠值 0-100」及备注「totalSleep = sleepProgress = sleepQuality = healthStatus.sleep」 |
| `sleepProgress` | 单夜 N | 同上 | 同上 |
| `sleepQuality` | 单夜 N | 同上。读取时由记录计算，不依赖可能未随结算刷新的预存值 | 同上；new-interface-1.md §2 |
| `sleepDuration` | 单夜 N | 该夜总睡眠（light+deep+other），格式「X小时Y分钟」；**不再向前结转旧夜次数值**——该夜无记录则为空串 | boom.v1.0.docx §3.1「睡眠时长，如"8小时10分钟"」；new-interface-1.md §2 三段时长 |
| `suggestedSleepDuration` | 近 7 个已结算夜次 [N−6, N] | max(8h, avg+std)，逐夜取主睡眠记录时长 | boom.v1.0.docx §3.1「统计过去7天平均睡眠时长avgSleepDuration与标准差stdSleepDuration；suggestedSleepDuration = max(8h , avgSleepDuration + stdSleepDuration )」 |
| `recoverySleepPercentage` | 单夜 N | 恢复性睡眠当日占比；取自 N 自己的 `DailySummary` 行（恢复评分阶段在同一夜次、睡眠区间口径下写入） | boom.v1.0.docx §3.1「恢复性睡眠当日占比」；口径依据恢复说明 §5.1、§10（睡眠区间交集、剔除清醒时段） |
| `recoverySleepDuration` | 单夜 N | 恢复性睡眠总时长，睡眠区间口径；同上取自 N 自己的行。v1.0 原算法（300 点 rmssd 稳定阶段窗口）已由恢复评分阶段的 Trestorative 口径取代 | boom.v1.0.docx §3.1「恢复性睡眠总时长」及其详细计算说明（历史版本）；恢复说明 §5/§10（现行口径） |
| `avgRecoverySleepPercentage` | 近 7 个已结算夜次 [N−6, N] | 上述占比的均值，与 `suggestedSleepDuration` 同一夜次窗 | boom.v1.0.docx §3.1「恢复性睡眠平均占比」 |
| `avgRecoverySleepDuration` | 近 7 个已结算夜次 [N−6, N] | 上述时长的均值 | boom.v1.0.docx §3.1「恢复性睡眠平均时长」 |

`sleep_status` 返回 `asOf`/`stale`（cross-day-update.docx §5「新的睡眠报告生成之前，
保留上一次的睡眠报告，并注明日期」：`asOf` = 报告夜次键日期；载荷另含 `sleepStatus`
区分 settled / in_progress / all_nighter / no_data / incomplete，不得统一当作没睡）。

## 3. 跨 API 同期对应关系

同一目标夜次 N 下，两张卡片的字段一一对应：

| sleep_status | recovery_status | 关系 |
|---|---|---|
| `sleepDuration` | `tsleepH` | 同一条 `Sleep` 记录、同一数值（格式不同） |
| `sleepQuality`/`totalSleep`/`sleepProgress` | `kSleep` 的输入 Tsleep | 同一总时长 |
| `recoverySleepPercentage`/`recoverySleepDuration` | `score` 等评分字段 | 同一 `DailySummary` 行、同一夜次、同一次 `_store` 写入 |
| — | `sleepStart` | 与 `sleepDuration` 同记录的入睡时刻 |
| `recoverySleepDuration` | `structure.summary.restorativeSleepMin` | **同夜次、同睡眠区间，算法不同**（见 §4） |
| `suggestedSleepDuration`/`avgRecoverySleep*`（[N−6, N]） | `trendDelta`（[D−7, D−1] vs [D−35, D−8]）、`baselineNights`（28 夜窗） | 均为有意的多夜窗口字段，各自窗口见上表；除标注外，两 API 的所有单夜字段同期 |

注意：`recoverySleep*` 可能非空而 `score` 为 `null`——恢复评分阶段对未达
基线/覆盖率门槛的夜次仍写入逐夜原始聚合值，但扣发正式分（恢复说明 §8
「返回空值」、§10 分档表）。这表示"该夜有恢复性睡眠数据、暂不评分"，
不是字段错位。

## 4. 已知的口径差异（有意保留）

1. **`structure.restorativeSleepMin` vs `recoverySleepDuration`**：同期
   （均为 N 的睡眠区间），但算法不同——前者为 LF/HF 色带分类的副交感主导
   片段累计（PDF §01「所有蓝色片段的累计时长写入……restorative_sleep_min」），
   后者为恢复评分阶段的恢复性占比口径（恢复说明 §5.1/§10）。两者数值可能
   不同，不得互相替代展示；PDF §04 解释限制明确其非深睡时长。
2. **多夜字段**：`trendDelta`、`baselineNights`、`confidence`、
   `suggestedSleepDuration`、`avgRecoverySleep*` 按设计覆盖多夜窗口
   （§7、§3、boom.v1.0 §3.1），与单夜字段并存是规格要求，不是错位。

## 5. 与旧文档/旧行为的偏差及理由

1. **默认目标：`boom.v1.0.docx` §3.1「不传则默认当天」→ 最新已结算夜次。**
   理由：(a) 进行中的"当天"没有已结算夜次，旧实现（默认最新
   `DailySummary` 行）在 08:00 后翻转到进行中日，`sleepDuration` 结转旧夜、
   质量/恢复字段取进行中日的占位值，`structure` 画出当天白天——同一张卡片
   三个时间段（活体回归见 §0.3）；(b) 恢复说明 §10 禁止在无法确定睡眠起止
   时出分，进行中日正属此状态；(c) 恢复说明 §1/§11 的评分语义是「昨晚/
   单日」。对齐要求（所有字段同期）优先于 v1.0 的默认值细节。
2. **`structure` 统计边界：PDF §04「输入夜间记录范围」→ N 的
   `[bed, wake]` 睡眠区间。** PDF §04 原文预留了变更路径：「若未来仅统计
   已确认睡眠的时段，需先与睡眠区间取交集并更新定义」——本文档即该更新。
   理由：(a) 与评分同期（恢复说明 §5/§10 要求评分在睡眠区间内统计）；
   (b) 旧 `night_date` 08:00 折叠口径对跨日界睡眠（本人群常态：结算均在
   08:00 后）会把图表与分数劈到不同夜次；(c) `timeBase.recordStart` 相应
   变为睡眠区间内首窗开始时刻，`durationMin` 为区间内首窗至末窗时长
   （PDF §03「T 为夜间记录时长」的口径随之更新为睡眠区间时长）。
3. **取消 `sleepDuration` 向前结转。** 旧行为（该夜无记录时结转最近完成
   夜次，曾有测试固定）使时长与其余字段分属不同夜次；与偏差 1 同理取消。
   该夜无记录 → 记录类字段为空，不借用旧夜数值。

## 6. 引用文档

| 文档 | 用途 |
|---|---|
| `docs/recovery_status.docx`（《BOOM 恢复分数计算说明》，代码注释所引《BOOM_恢复分数计算说明_完整版.docx》对应内容，§3–§10 与代码注释逐节对应） | 评分公式、28 夜基线、趋势窗、缺口链、展示分档、数据质量门槛（§3、§4、§5、§6.2、§6.3、§7、§8、§9、§10、§11） |
| `docs/recovery_status_ui.pdf`（夜间自主状态 v0.6） | 图表平滑/合并/统计边界/解释限制（§01、§02、§03、§04） |
| `docs/boom.v1.0.docx` §3.1–§3.4 | 睡眠页面字段定义、healthStatus.sleep 备注、suggested/recovery 均值算法、date 参数原文 |
| `docs/new-interface-1.md` §1、§2、§3.1 | Sleep 上传字段语义（结算时刻/入睡/醒来/三段时长）、steps/calorie 日累计、spo2=0 语义（广播秒 vs 历史补秒） |
| `src/newboom/boom/nights.py` 模块文档 | 睡眠锚点设计记录（本次对齐变更的权威说明） |
| `tools/detect_counter_resets.py` | 设备日界 08:00 的实测依据（活体数据翻转检测） |