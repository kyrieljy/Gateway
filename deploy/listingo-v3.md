# Listingo 三级容灾联调与部署交接

## 本次交付

- 2026-12-13 网关实现版本 `0f9bea8f064568c77f57fb6dfdef284ffb35a3fc`，基线 `520fc97`。本地全量测试 192 项通过。上游、通知及费用为模拟验收，未验证实际付费请求。
- 本次未推送、未部署、未更改生产配置。胜算云默认关闭，本次未启用。线上镜像、Listingo 专线和方舟开关未实地复核。上线时另记运行镜像摘要、对应 Git SHA、时间和三条线路的实测状态，不能用本地版本代填。
- 客户端只需 Listingo 专线密钥。客户端原有胜算云直连、LLM 备用和网关离线时的外部接管均须停用。生图、视频及业务排队由调用方管理。此仓库不操作外部项目。
- **放量前确认客户端接受下表全部 5 个 L3 原因。** 早期两项白名单缺少 `ark_budget_exhausted`、`ark_disabled`、`ark_auth_error`。拒收成功结果可能造成重复费用。

## 接口与响应白名单

沿用 [V2 的请求头、租户摘要和六种 WorkBuddy 故障判定](listingo-v2.md)。非流式 `POST /v1/chat/completions`，每次 HTTP 尝试独立 `X-Request-ID`，客户端时限 225 秒，网关总时限最多 210 秒。响应正文的 model 仍为请求模型。按以下组合同时校验 `X-Gateway-Upstream` 与 `X-Gateway-Fallback-Reason`。

| 实际线路 | 合法原因 | 适用范围 |
|---|---|---|
| `l1_workbuddy` | `none` | 所有专线请求 |
| `l2_official` | `workbuddy_quota_exhausted`、`workbuddy_auth_error`、`workbuddy_no_available_account`、`workbuddy_circuit_open`、`workbuddy_rate_limited`、`workbuddy_connect_timeout` | 仅获准普通任务 |
| `l3_shengsuanyun` | `ark_connect_timeout` | 方舟建连超时，确认未发送 |
| `l3_shengsuanyun` | `ark_circuit_open` | 方舟专线熔断，本次未派发 |
| `l3_shengsuanyun` | `ark_budget_exhausted` | 方舟独立日预算不足以预占本次最高费用 |
| `l3_shengsuanyun` | `ark_disabled` | 方舟开关关闭、未配置或未满足计费配置条件（含零预算） |
| `l3_shengsuanyun` | `ark_auth_error` | 方舟返回 401 或明确指示 API Key 失效的 403 |

普通任务使用 `doubao-listingo-resilient`，必须传单值 `X-Listingo-Task-Type: ordinary` 和 64 位十六进制 `X-Tenant-ID`。专线密钥摘要必须在 `LISTINGO_ARK_CLIENT_SHA256` 白名单内，关闭方舟时也要保留。托管与辅助任务使用 `doubao-workbuddy-only`，类型为 `hosted` 或 `auxiliary`，仅接受 L1。所有 L3 路径必须先通过 WorkBuddy 容灾证据校验。禁止将胜算云用作通用路由或客户端指定模型。

方舟连续 3 次建连超时后熔断 60 秒，之后只放行一次恢复试探。普通 403、429、5xx、读写超时、无效结果、内容过滤、账本读写故障和预占释放失败均不触发 L3。方舟日预算是网关本地账本，不根据任意上游错误推断余额。切换时剩余时限须覆盖下一条线路的完整时限。

- 满槽返回 503 与 `workbuddy_busy`、`ark_busy` 或 `shengsuanyun_busy`，按 `Retry-After` 延迟回队。短期 WorkBuddy 限流沿用 429。胜算云无法配置或核算时返回 503 `shengsuanyun_disabled`，预算不足返回 429 `shengsuanyun_budget_exhausted`。
- `workbuddy_timeout`、`ark_unavailable`、`shengsuanyun_failed` 及网关响应丢失均应保守处理，不能据此自行调用其他模型。未知执行在单进程内按专线、租户、任务类型、模型和原始请求体保护 225 秒。重启不保留保护窗口，业务端须单独核实执行结果。网关不可达时暂停派发。
- `X-Gateway-Reused: true` 表示复用。成功的 WorkBuddy 响应可缓存 120 秒，付费线路仅合并在途请求，合并不重复占槽或计费。

## 配置与核验

1. 按 [V1](listingo-v1.md) 和 [V2](listingo-v2.md) 配置单网关 Worker、受限 WorkBuddy 组与巡检共享持久卷。网关与巡检使用同版本。确认 `LISTINGO_MAX_CONCURRENCY=12`、`WORKBUDDY_MAX_CONCURRENCY=12`、`LISTINGO_ARK_MAX_CONCURRENCY=12`，方舟每日 10 元。普通、托管、辅助任务合计最多 12 个执行槽，低于 12 的原配置仍生效。
2. 从 [环境变量模板](../.env.example) 读取 `LISTINGO_SHENGSUANYUN_*`。独立密钥只注入网关。模型和 PRICE_MODEL 均设为 `bytedance/doubao-seed-2-0-mini`。BASE_URL 使用[胜算云聊天补全接口](https://lean.shengsuanyun.com/apidocs/egw-v1-chat-completions-post)完整 HTTPS 地址，支持项目路径和原有 `https://router.shengsuanyun.com/api/v1/chat/completions`。禁止使用自动路由 ID。
3. 独立并发 12、日预算 10 元、超时 55 秒。输入上界至少 262144，默认输出上界 32768。启用前按该账号合同核实[模型目录](https://router.shengsuanyun.com/api/v1/models)、图片计价、最长上下文、关闭思考和用量字段。按每百万 token 人民币填写覆盖全部分档的输入、输出最高费率。无法确认上界或存在额外收费时保持关闭。网关以最高费率乘实际 usage 保守估算，可能高于供应商账单。
4. 先以 `LISTINGO_SHENGSUANYUN_FAILOVER_ENABLED=false` 发布。确认单独授权生产操作、客户端白名单与计费参数后，再设为 true 并重建网关和巡检。巡检只需开关和原巡检配置，无需供应商密钥。任一专线付费开关启用时持续刷新账号组证据。
5. 检查 `/health`、专线 `GET /v1/models` 和管理员 `GET /admin/capacity`。模型可见仅表明客户端获准。核对 channels 下的 `listingo`、`listingo_global`、`listingo_ark`、`listingo_shengsuanyun`。逐项记录 enabled、pool_evidence、budget.known、剩余金额、in_flight、available、last_hour。胜算云 health 根据最近一次实际调用更新，unknown 表示尚无样本，不能等同于已验证可用。单独授权后才进行真实付费联调。
6. 按小时核对真实执行数、成功率、延迟和切换原因。飞书分别报告方舟和胜算云接管次数，胜算云预算含预占达到 80%、不足、异常、待对账和恢复均有通知。并发上限代表准入配置，持续吞吐需另行实测。

## 费用、回滚和复验

按北京时间派发日分别核算 SQLite 的 `listingo_ark` 和 `listingo_shengsuanyun`，金额单位为十亿分之一元。两条付费线路目标预算共 20 元/日。以请求 ID 的 SHA256 前 16 位 trace 关联，L3 行保留 wb_reason 和 reason。确认未执行时释放预占，缺失有效 usage、未知执行或取消时保留待核对金额并跨日计入。先备份，再按已核实的账单处理 spent 为空的记录。

只回滚第三级时关闭 `LISTINGO_SHENGSUANYUN_FAILOVER_ENABLED`，重建网关和巡检，确认不再新增 L3 调用。**停用全部付费线路还须关闭 `LISTINGO_ARK_FAILOVER_ENABLED`**。单独关闭方舟会让符合条件的普通请求转胜算云。需要回滚镜像时先排空在途请求，保留账本和持久卷。

本地复验运行 `python -m pytest -q`。专项用例见 [三级路由测试](../tests/test_shengsuanyun.py)，含三路混合并发、在途合并、未知结果保护、告警、跨日预算及关闭回退。无需真实密钥。
