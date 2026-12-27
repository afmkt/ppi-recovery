# 「cross day update」变更摘要（API 层面）

对应提交 `f068149`（2026-12-28），落实 `docs/cross-day-update.docx` 跨日数据需求。核心设计：**负荷日以真实起床时间为界** `[wake_D, wake_{D+1})`，凌晨 0 点只翻日历标签、不重置任何累计数据；08:00 降级为备用日界。以下按 API 变化归类。

## 一、新增端点（5 个）

| 端点 | 说明 |
|---|---|
| `POST /devices/{address}/wake_confirm` | 手动确认起床时间（设备无法识别时：通宵、断电、识别失败）。幂等写入 `WakeConfirmation`，并回退 re-key 水位线触发 worker 按确认时刻重算受影响日期；后续真实睡眠记录到达时以真实数据为准 |
| `POST /devices/{address}/fallback_time` | 设置备用日界小时（0–23，长期夜班用户），写入 `Device.fallback_wake_hour`，默认仍为 08:00；修改后触发重算 |
| `GET /devices/{address}/day_boundary` | 返回当前日界运行时视图：`day`（负荷日，0 点不变）、`start`（起始时刻）、`source`（wake/manual/fallback）、`calendarDate`、`sleeping`（是否仍在睡）、`fallbackHour`。供 App 在 0 点后正确标注「日历已翻、数据日未翻」 |
| `GET /devices/{address}/sport_sessions` | 完整跨日运动记录：从分钟负荷曲线检测连续会话（允许 3 分钟 idle 间隙、至少 10 分钟），跨 0 点/跨日界的运动是**一条记录**（`crossDay` 标记），返回 start/end/durationMin/totalLoad/totalTss/peakHr；参数 `startDate`/`endDate` 可选（默认近 7 天） |
| `GET /devices/{address}/sleep_naps` | 午睡/补觉单独记录（低于主睡眠阈值 2h 的已结算记录），不参与夜次报告、不重置负荷日；返回 date/bedtime/waketime/durationMin/type |

## 二、既有端点的响应字段变化

- **`DatePoint`（所有趋势曲线点）新增 `ts` 字段**：滚动窗口模式的盘中小时点（`YYYY-MM-DDTHH:00`）；日线点为 `null`。
- **`GET /sleep_status`**：
  - 载荷新增 `sleepStatus`，区分夜次状态：`settled` / `in_progress` / `all_nighter`（有佩戴无睡眠）/ `no_data`（无监测数据）/ `incomplete`（有数据未结算）——不再统一当作"没睡"。
  - 新增 `asOf` / `stale`（继承 `StaleFields`），标注报告夜次日期，新报告结算前保留上一份报告并注明日期。
  - 无数据不再伪造 7h/质量 75/23:00 等默认值。
- **`GET /energy_status`**：新增 `energyIncomplete` 标记——数据缺失无法完成计算时明示，不以 0 代替（§7）。
- **`GET /go`（首页）**：取数从"最新 DailySummary"改为**当前负荷日**的 summary（00:30 时仍是昨天那个继续累计的日），与详情页同源一致；`healthStatus.sleep` 无数据时为 0 并由 `asOf`/`stale` 标记；`DailySummary.sleep_score` 列默认值 50 → NULL（不再悄悄伪造分数）。
- **HRV 曲线**（状态页 `hrvData`、睡眠页 HRV）：选取方式从 `night_date` 桶改为与该夜 `[bed, wake]` 区间重叠——修复 08:00 折叠把跨日界的夜劈成两段的问题。

## 三、参数与语义变化（向后兼容）

- **趋势类端点日期参数改为可选**：`/energy_trend`、`/load_trend`、`/sport_load`、`/sleep_trend`、`/sleep_mode`、`/atlctl`、`/body_metrics`、`/readiness` 的 `startDate`/`endDate` 由必填改为可选，默认"结束日=今天、开始日=前 6 天"。
- **滚动 24h 模式**（§4）：`/energy_trend`、`/body_metrics`（heartRate/hrv）、`/readiness` 在**两个日期都不传**时返回 `[now−24h, now]` 的小时级点（带 `ts`）；传日期则保持原按日历史模式。注意：静息心率/血氧/ATL/CTL 本质是按日指标，窗口模式退化为返回窗口覆盖的日点。
- **统一日解析**（§1/§7 首页与详情页一致）：`/load_status`、`/energy_status`、`/status`、`/calendar_tables`、`/go` 全部经 `dayboundary.resolve_request_day`——不传 `date` 返回当前负荷日；`date`=日历今天且处于 0 点–起床/备用窗口时同样钳制到当前负荷日；`asOf` 始终报真实服务的日期。
- **`/calendar_tables`**：`sleep` 页签在"请求今天但今天无已结算记录"时回退到最新已结算夜次；`review` 页签保持字面日历日（它本是 HourlyStatus 时钟视图）。
- **睡眠归属键变化**：`Sleep.night_date` = 最终起床日期（原为结算时刻的 08:00 折叠）。影响睡眠/恢复类 API `date` 参数的选择语义，但与负荷日标签同键对齐。

## 四、上传 API（行为变化，契约不变）

- `POST /ppi`、`POST /sleep` 内部接入 `clock_skew_guard`：入站数据比库内最新 PPI 早超 10 分钟判为时钟回拨/多天未同步，回滚分钟游标使其按实际事件时间幂等重处理；另修复首条 PPI 被游标永久跳过的丢数据问题。
- `POST /sleep` 提交后触发 `request_rekey`：睡眠结算/修改/删除会使受影响日的分钟重新归日、`DailySummary` 重算并重跑 finalize 链（回溯上限 35 天）。

## 五、数据模型（自动迁移，无需手动操作）

- 新表：`WakeConfirmation`、`SportSession`；新列：`Device.fallback_wake_hour`、`MinuteMetric.energy_pressure`（连续能量轨迹 P(t)，跨日界不清零、不再按日基线重置）。
- worker 新增 `Rekey`（重归日）与 `SportSession`（运动检测）两个阶段。

## 兼容性提示

- 所有既有端点路径不变；趋势端点的日期参数从必填变可选属放宽，不破坏现有调用方。
- 响应新增字段（`ts`、`sleepStatus`、`energyIncomplete`、`asOf`/`stale`）为增量扩展，App 端可利用它们做 0 点后的正确展示（配合 `/day_boundary`）。
- 存量库首次运行会自动重建最近 35 天分钟数据的日界归日；更早历史保持旧键。
- 超量恢复黄金窗口文案由硬编码「次日 10:00–14:00」改为按 TSB/CTL 动态计算（阈值待产品细化）。

完整实现说明见 `docs/cross-day-update-compliance.md`，回归测试见 `tests/test_cross_day.py`（20 项，按需求条款组织）。