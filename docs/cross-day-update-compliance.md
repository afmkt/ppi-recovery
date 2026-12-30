# 跨日数据更新 — 实现合规说明（cross-day-update.docx）

> 更新：2026-12-27。本文档记录 `docs/cross-day-update.docx`（BOOM APP 跨日数据更新需求）
> 各条款在代码中的落地位置、口径与临时决策。核心实现：`src/newboom/dayboundary.py`
>（动态日界引擎）+ `src/newboom/boom_compute.py`（管道）+ `src/newboom/boom/*`（读取面）。
> 回归测试：`tests/test_cross_day.py`（20 项，按条款组织）。

## 0. 日界模型（总设计）

**负荷日（load day）D = `[wake_D, wake_{D+1})`**：以用户每次主要睡眠结束、真正起床的
时刻为新一轮负荷统计的开始（§2）。0 点只翻日历标签，不重置任何累计数据（§1）。

`dayboundary.resolve_boundary(session, device, t)` 的解析顺序：

1. **真实起床**：最近一条已结算的**主睡眠** `Sleep` 记录的 wake（= `time − awake_time`），
   要求 `wake ≤ t` 且 `total ≥ MAIN_SLEEP_MIN_SECONDS`（2h；更短的已结算记录是午睡，
   永不作为分界，§2/§5）。
2. **手动确认**：`WakeConfirmation`（`POST /devices/{address}/wake_confirm`，§3）。
   同一夜已有真实记录时**记录优先**（§3「如果后续获取到了准确的睡眠数据，需要按照
   真实起床时间重新计算」）；确认时间更新时（设备未识别到该夜睡眠）以确认时刻为准。
3. **备用时间**：默认 08:00（`NIGHT_START_HOUR`），夜班用户可自设
   （`Device.fallback_wake_hour`，`POST /devices/{address}/fallback_time`，§3）。
   触发条件：W 之后的某一夜未结算（无主睡眠记录），且此刻**并非仍在睡眠**
   （最近 PPI 在 `STILL_ASLEEP_RECENCY_S`=30min 内且为睡眠活动状态 → 「早上8点还在
   睡觉，继续等待用户起床」，§2）。等待有上限 `STILL_ASLEEP_MAX_WAIT_H`=30h：连续多日
   未识别到睡眠时，每天 08:00 照常重置（§3）。
4. 无法判断起床时间的各种情况（通宵未睡、未佩戴、设备断电/断连、识别失败）都落到
   备用时间分支（§3）。

`GET /devices/{address}/day_boundary` 暴露当前日界（day/start/source/sleeping/
calendarDate/fallbackHour），App 可据此在 0 点后正确标注「日历日期已翻、数据日未翻」（§1）。

**重算（§3）**：睡眠记录结算/修改或手动确认起床后，上传侧调用
`dayboundary.request_rekey` 回退 `REKEY` 水位线；worker 的 `process_rekey` 阶段对
`[wake, now]`（上限 `REKEY_LOOKBACK_DAYS`=35 天，按天分片遍历 PPI）重建
`MinuteMetric`：每分钟按当前日界重新归日，日内累计 S1/tss 与连续能量轨迹同步重算，
受影响日的 `DailySummary` 重算并强制重跑 finalize 链（ATL/CTL/TSB + 黄金窗口文案）。
文档示例「5 点起床、6 点跑步、9 点同步 → 6 点跑步必须计入新的一天」由
`tests/test_cross_day.py::test_late_synced_run_moves_into_the_new_day_after_wake_settles`
固定。

## 1. 凌晨 0 点：只翻日历，负荷继续累计

- 分钟归日不再用固定 `night_key` 折叠，而是 `dayboundary.boundaries_over` 的分段解析：
  0 点后、起床（或备用时间）前的分钟仍属于前一负荷日，累计继续（§1）。
- **延迟 finalize**：旧管道在 0 点后约 10s 就 `_finalize_one_day`，把 `total_load`/
  `energy_end_f`/ATL/CTL 冻结在 0 点值，0 点后到起床前的负荷永远进不了日合计（曲线却
  继续增长）——即「首页有数、详情页归零」的根因之一。现在 `finalize_daily_summaries`
  只在**当前负荷日已越过该日界**后关闭该日；期间到达的分钟触发重 finalize
  （`last_valid_energy_ts` 对比最新分钟时间戳），合计变化后强制重跑后续日的 ATL/CTL 链。
- 读取面统一用 `dayboundary.resolve_request_day`：不传 `date` → 当前负荷日；
  `date` = 日历今天但处于 0 点–起床/备用窗口 → 同样服务当前负荷日（`asOf` 报真实日期）。
  `/load_status`、`/energy_status`、`/status`、`/calendar_tables`、`/go` 全部一致（§7
  首页与详情页一致）。回归：`test_home_and_detail_pages_agree_after_midnight`。

## 2/3. 重置时点与特殊情况

见 §0 模型。补充：

- 半夜醒来上厕所/翻身、午睡不重置：只有**主睡眠**的最终 wake 是分界（§2）。
- 连续多日未识别到睡眠：每天备用时间重置一次（§3，由 `F` 逐日前移 + 等待上限实现）。
- 设备日计数器（steps/calorie）仍按固件 08:00 日界读取——那是设备行为，不随用户起床
  时间变化（`boom/load.py` 内注释保留）。

## 4. 储能/身体状态/心率/HRV/黄金窗口：连续计算 + 滚动 24h 趋势

- **储能改为连续轨迹**（取代 boom.calculation.md §8 的按日 E_d/F_d 再基线）：
  `MinuteMetric.energy_pressure` 存 P(t)，每分钟 `P ← P·exp(−Δt/τ) + load_delta`
  （τ=`TAU_BASE`），`F = FIRST_ENERGY − 0.5·T_d·sigmoid(P)`。P 从上一条存储分钟延续，
  **跨任何日界/入睡/起床都不清零、不再基线重置**；夜间无负荷时 P 衰减、能量连续回升。
  `energy_end_f` = 当日最后有效分钟的连续能量快照；`energy_start_e` = 日初快照
  （仅供 §4.1 充/耗能展示）。`recover_start_energy` 保留为遗留函数（迁移工具用）。
  测试：`test_minute_metric_energy_is_continuous_across_midnight`。
- **sigmoid 参数按 P(t) 重新标定**：§8 的 m=125、s=45 是为「按日累计 totalLoad」（每天
  ~100–300）标定的；连续衰减压力 P(t) 在普通活跃日仅 ~10–100，沿用旧参数会让 P 落在
  sigmoid 平坦下尾（sigmoid(P)≈0.05–0.15），储能全天几乎不下降（卡在 ~95–100）。
  现改为 m=30、s=20，并在 `_sigmoid` 内归一化使 S(0)=0（零负荷规则对任意 P 成立）。
  测试：`test_energy_drains_under_sustained_intraday_load`。
- **超量恢复黄金窗口**：不再硬编码「次日 10:00 – 14:00」，`_supercomp_text(atl, ctl, tsb)`
  按训练负荷状态计算（TSB=ATL−CTL，正=疲劳；CTL≥30 且 TSB≤−10 → 窗口开启），每日
  finalize 时刷新。阈值为工程默认，待产品规格细化。
- **滚动 24h 趋势**（§4「默认展示从当前时间往前推24小时」）：`/energy_trend`、
  `/body_metrics`（heartRate/hrv）、`/readiness` 在**不传 startDate/endDate 时**返回
  `[now−24h, now]` 的小时级点（`DatePoint.ts` = `YYYY-MM-DDTHH:00`）；传日期则保持原
  按日历史模式。HR/HRV/能量/状态本就有分钟级/5分钟级/小时级数据源；静息心率、血氧、
  ATL/CTL 本质是按日指标，窗口模式 returns 覆盖窗口的日点（数据粒度限制，已注明）。
- 心率/HRV 数值本身一直是连续的（分钟/窗口级，从不归零）；本次修正的是展示分组：
  状态页 `hrvData` 与睡眠页 HRV 曲线从 `night_date` 桶改为按 `[bed, wake]` 重叠选取
  （08:00 折叠会把跨日界的夜劈成两段）。

## 5. 睡眠数据

- **归属最终起床日期**：`Sleep.night_date` = wake-date（不再是结算时刻的 08:00 折叠）；
  `main_record_for_day(day)` 按 wake 归属取主记录；`DailySummary`、恢复评分 28 夜基线、
  趋势键全部随之对齐（与负荷日标签同键：唤醒 D 日清晨的睡眠归属 D，其起床开启负荷日 D）。
- **跨 0 点不拆分**：一条 `Sleep` 记录即整夜（原本如此）；睡眠期 HR/HRV/血氧曲线按
  `[bed, wake]` 选取，不跨日拆分。
- **保留上次报告并注明日期**：默认目标 = 最新已结算夜次（原有行为）；新增 `asOf`
  （= 夜次键日期）与 `stale`（`sleep_status` 载荷继承 `StaleFields`）。
- **午睡/补觉单独记录**：新增 `GET /devices/{address}/sleep_naps`（`sleep_naps`，
  低于 `MAIN_SLEEP_MIN_SECONDS` 的已结算记录）；午睡不参与夜次报告、不重置负荷日；
  其负荷经分钟曲线照常影响储能/恢复（能量连续模型天然包含）。
- **区分没睡的原因**：`sleep_status.sleepStatus` ∈ `settled` / `in_progress`（夜次未结束）
  / `all_nighter`（有佩戴数据、无睡眠状态）/ `no_data`（无监测数据：未佩戴/未同步/断电，
  现有设备信号无法进一步区分，已注明）/ `incomplete`（有睡眠数据未结算：识别失败/待同步）。
- **无数据不造假**：`_extract_sleep_metrics` 不再伪造 7h/质量75/23:00；无主睡眠记录时
  `sleep_quality`/`sleep_score`/`bed_time_val`/`rest_heart_rate_val` = NULL，状态分仅由
  基础分+扣罚组成。`DailySummary.sleep_score` 的列默认值从 50 改为 NULL（SQLModel 会把
  显式 None 落回列默认值——旧默认会悄悄伪造分数）。`/go` 的 `healthStatus.sleep` 在无
  数据时为 0 并由 `asOf`/`stale` 标记，不再是虚假的 75。

## 6. 跨日运动

- 新增 `SportSession` 表 + worker 阶段 `process_sport_sessions`：从 `MinuteMetric`
  连续运动分钟（`tss_delta > 0` = HR 超过 45%-HRR 阈值）检测会话，允许
  `SPORT_SESSION_GAP_MIN`=3 分钟 idle 间隙，至少 `SPORT_SESSION_MIN_MIN`=10 分钟；
  跨 0 点/跨负荷日界的骑行是**一条记录**（`GET /devices/{address}/sport_sessions`，
  含 `crossDay` 标记）。
- 负荷归属：每分钟 `load_delta` 在计算时已按其负荷日入库，跨界会话的各时段负荷自然
  计入对应周期，不重不漏（§6）。检测器为临时口径（config 可调），待产品规格细化。

## 7. 其他特殊情况

- **时钟回拨/跨时区**：上传侧 `clock_skew_guard`（`newboom/upload.py`，两个路由共用）：
  入站 PPI 比库内最新 PPI 早超过 `CLOCK_SKEW_TOLERANCE_S`=10min → 回拨
  `MINUTE_METRIC` 游标，使被覆盖区间按实际事件时间重 processing（分钟级 upsert，
  不重不丢）；同时这也是「多天未同步后重传」的恢复路径。时区仍按设备本地 naive 时间
  处理（`Device.tz` 仅信息用）——跨时区旅行的完整支持需要 UTC 化改造，超出本需求范围，
  已注明。
- **多天未同步**：分钟级回填原有；新增 `_ensure_late_day_summaries`：游标空过时、
  但有分钟数据的已关闭日补建 `DailySummary` 行，再由 finalize 关闭。
- **修改睡眠/补录/删除**：睡眠上传（含同键更新）触发 rekey → 受影响日重算；删除/
  补录运动暂无端点（数据模型无独立运动录入通道），待产品定义。
- **首页与详情页一致**：见 §1 的统一日解析；`/go` 与 `/load_status` 同源
  `day_total_load`。
- **缺失/未同步/正在计算/真实为 0 区分**：现有 `asOf`+`stale`（无数据 vs 陈旧）、
  LOCF `carried`（回填值）、`sleepStatus`（睡眠原因区分）保留；新增
  `energy_status.energyIncomplete`（数据缺失无法完成计算，不以 0 代替）。「正在计算」
  暂无独立状态字段（开日汇总本就是滚动值，`asOf` 标注其日期）。
- **首行 PPI 丢失修复**：分钟游标原以首条 PPI 时间 seeding 且用 `>` 过滤，首条 PPI
  （及其整分钟桶）被永久跳过——现以 `首条 − 1s` seeding（§7 不丢数据）。

## 迁移注意（存量数据库）

- 新列：`device.fallback_wake_hour`、`minutemetric.energy_pressure`（自动迁移）；
  新表：`wakeconfirmation`、`sportsession`（`create_all` 自动建）。
- 存量 `energy_pressure` 为 NULL：能量轨迹从重建/新分钟起以 P=0 起步（首个重建区间
  之前的旧曲线保持原值，之后连续）。
- 存量 `MINUTE_METRIC` 仍按旧 08:00 折叠归日：首次 `process_rekey`（水位线为空）会
  对最近 `REKEY_LOOKBACK_DAYS`=35 天做一次性重建（按天分片，内存有界）；更早的历史
  保持旧键，如需全量重刷可离线跑同一路径。

## 文档间关系

- `docs/api_time_frames.md`：已同步更新（夜次键=起床日；sleep_status 返回 asOf/stale）。
- boom.calculation.md §8（按日 E_d/F_d）：被本文 §4 的连续能量模型取代（cross-day doc
  优先）；`recover_start_energy` 保留为遗留参考。
- 恢复分数（recovery_status.docx 系）不受影响：仍按夜次单夜语义，键随 wake-date 对齐。