# Listingo 普通任务容灾 V2

本文记录双线路基线。启用胜算云后，以 [V3 交接](listingo-v3.md) 为准。要停用所有付费容灾，必须同时关闭方舟与胜算云专线开关。

本地实现，默认关闭。只有网关承担切换与费用核算。Listingo 负责识别任务、按返回时间回队、决定业务恢复。无需改动 MoLink、会员排序或扣豆逻辑。

## 接口

在 Listingo 服务端使用专用 Bearer 密钥。用 `GET /v1/models` 验证授权，模型可见只表示路由获准。切换前还要核对容量、授权组和预算。禁止交付网关管理员、面板或方舟密钥。

- 托管、辅助和旧请求继续使用 `doubao-workbuddy-only`，任何情况下都不付费。可选 `X-Listingo-Task-Type` 取值为 `hosted`、`auxiliary`、`ordinary`。
- 获准普通任务使用 `doubao-listingo-resilient`，单值 `X-Listingo-Task-Type: ordinary` 和 `X-Tenant-ID` 必填。后者由可信后端对带域分隔的内部账号标识做 HMAC-SHA256，使用客户端密钥，传 64 位十六进制。网关校验格式与凭证授权，不能从摘要反推出业务身份，密钥和任务分类必须留在可信后端。
- 请求沿用非流式 `POST /v1/chat/completions`，每次 HTTP 尝试独立 `X-Request-ID`。网关总时限最多 210 秒，Listingo 设 225 秒。WorkBuddy 默认 120 秒，调用方舟前须有完整的方舟时限，默认 55 秒。
- 校验响应 `X-Gateway-Upstream` 与 `X-Gateway-Fallback-Reason` 的组合。WorkBuddy 为 `l1_workbuddy` 和 `none`。仅限 V2 普通任务接受 `l2_official` 和下表任一原因。**Listingo 原四项白名单需要增加最后两项**，同步后再放量。
- 复用键隔离凭证、租户、原始请求体、任务类型、模型和策略。WorkBuddy 成功缓存 120 秒，付费结果只合并在途，完成后重新检查主线路。检查 `X-Gateway-Reused`，不要将合并计作真实吞吐。

| 方舟回退原因 | 必要证据 |
|---|---|
| `workbuddy_quota_exhausted` | 组内账号确认积分耗尽。密钥日限额、总限额均禁止绕过 |
| `workbuddy_auth_error` | 授权组所有账号失效。客户端或 Sidecar 密钥被拒时禁止付费 |
| `workbuddy_no_available_account` | 组内没有账号，或全部失效和积分耗尽并存 |
| `workbuddy_circuit_open` | 持续服务故障已熔断，后续新请求可切换。默认连续 3 次，专用通道冷却 60 秒后单请求试探 |
| `workbuddy_rate_limited` | 同一目标模型的整组限流持续至少 60 秒，或最早恢复仍需超过 60 秒 |
| `workbuddy_connect_timeout` | 建立连接超时，能确认没有发送 HTTP 请求 |

单账号故障优先由 Sidecar 换号。网关不额外重试推理。正常满槽返回 503 和 `workbuddy_busy`，短限流返回 429 和 `workbuddy_rate_limited`，按 `Retry-After` 释放执行位置并延迟回队。等待从巡检首次确认整组限流起算，按组和目标模型连续计时。网关不持有 60 秒的排队请求。没有足够证据时不自动花钱，60 秒是触发评估的阈值，无法保证用户在 60 秒内获得结果。

首段、写入、读流、总执行超时及 Sidecar 返回 `503 upstream_timeout` 都可能已有消耗。结果未知时返回 504 和 `workbuddy_timeout`。同一进程内对相同 V2 请求保护 225 秒，期间不重复派发。方舟执行失败返回 503 和 `ark_unavailable`，同样保护 225 秒。保护窗口不跨进程重启，Listingo 应保留业务幂等标识和未知状态，核实后再决定重试。

## 启用与费用

1. 先使用 [V1 接入说明](listingo-v1.md) 配好独立凭证。Sidecar 密钥绑定国内账号组、精确模型名、额度，不允许外部目标。网关和巡检使用同一版本、同一持久监控数据库。先启动巡检建立数据库，面板令牌仅给巡检。单网关 Worker。
2. 按 `.env.example` 配置 `LISTINGO_ARK_CLIENT_SHA256`，仅填写获准专用客户端密钥的 SHA256 小写十六进制摘要，多项逗号分隔。使用已批准的方舟配置，须满足 `L2_FALLBACK_ENABLED=true`。独立并发默认 2，不改变 WorkBuddy 共享并发。
3. 本轮设 `LISTINGO_ARK_DAILY_CNY=10`，限制 Listingo V2 专用容灾每天最多 10 元。发布时须在目标环境显式配置，缺省或为 0 时禁止付费。普通自动路由及其他方舟用量不计入此账本。只允许可核实的固定单价模型，须将 `LISTINGO_ARK_PRICE_MODEL` 精确绑定 `L2_MODEL`，填入每百万输入和输出 token 的人民币价格，最多三位小数。输入上界须为服务商强制执行的最大可计费输入量，含全部图片和模板。输出上界须覆盖全部计费输出，未传 max_tokens 时网关下发此值。阶梯定价、额外计费项目、上界不明时保持关闭。
4. 网关与巡检同时配置 `LISTINGO_ARK_FAILOVER_ENABLED=true` 并重建相应容器。巡检约每 3 秒更新脱敏分组状态。超过 10 秒、模型未授权或证据不明时禁止付费。刚收到账号池拒绝时最多等 4 秒获取新快照，期间不占推理槽位。未配置价格、数据库不可用返回 `ark_disabled`，预算不足返回 `ark_budget_exhausted`，满槽返回 `ark_busy`。禁止回到通用自动路由。
5. 通过管理员 `GET /admin/capacity` 查看 `channels.listingo_ark` 的 `enabled`、`pool_evidence`、`in_flight`、`available`、`last_hour` 和 `budget`。检查模型状态及时效、剩余金额和模拟故障矩阵后，由 Listingo 负责人在后端切换普通任务。默认仍按 WorkBuddy 共享总量 2 验收。

北京时间自然日按派发日核算。SQLite 表 `listingo_ark` 的 held 和 spent 单位为十亿分之一元。预算预占使用配置的输入上界与本次输出上限，结算依据完整 usage。缺失、失败或取消保留整笔预占，跨日、跨重启继续计入，禁止自动清零。按 trace（请求 ID 的 SHA256 前 16 位）、时间和回退原因核对方舟账单。仅在已核实后由管理员备份并对仍为 NULL 的 spent 补录实际费用。预算按配置费率估算，须定期对账。飞书报告首次切换、预算使用含预占达到 80%、预算不足、异常和恢复。

## 生产联调参数

2026-12-13 为 `doubao-seed-2-0-mini-260428` 增加分档核算，作为上面固定单价规则的唯一例外。仅限常规在线非音频，关闭思考，固定 `service_tier=default`。按[方舟模型价格](https://console.volcengine.com/ark/region:cn-beijing/docs/model-pricing)配置输入与输出最高费率 0.80 和 8.00 元每百万 token。按 229376 输入和本次输出上限预占，默认输出上限 32768。结算按输入 32000、128000 分界分别取最高价的四分之一、二分之一、全额。分界和缓存折扣按保守口径处理，网关计入费用可能高于实际账单。模型、价格或计费规则变化须先关闭再复核。

双账号各 6，WorkBuddy 共享与专用上限均为 12，Listingo 方舟容灾上限独立设为 12。上述值覆盖初始灰度档，仅表示配置上限。普通任务先分档实测，不能据此推定已达到持续 12 并发。

## 验收与回滚

运行 `python -m pytest -q`。专项测试使用模拟 WorkBuddy、方舟和通知，不需要业务账号。覆盖两账号状态、限流阈值、超时阶段、在途合并、跨租户隔离、预算竞争、跨日、熔断及恢复。未授权真实费用前不得运行付费验证。

回滚先关闭网关 V2 开关并重载，确认不再新增付费。由 Listingo 负责人切回 V1 专用模型。保留原镜像、账本和未结算记录，等在途请求结束后再回滚到支持专用隔离的版本。普通客户的通用路由不受此开关控制。
