# Listingo 专用通道 V1 接入与验收

2026-12-13，基于 ModelGateway `541b722` 的工作区改造。未发布到生产。网关和监控进程需使用同一版本。生产基线 2 来自交接单，未登录生产复核。

## 本轮结论

单个国内区授权账号在隔离试点中达到 **4 个同时执行的 WorkBuddy 请求**。尚未证明 4 个长期稳定并发或 6–8 个有效并发。上线前继续按 2 安排，等账号、专用密钥、业务契约和持续压测验收后再放量。

| 真实验证 | 请求数 | 技术通过 | 严格样例通过 | P50 / P90 / P95 毫秒 | 脱敏请求 ID 示例 |
|---|---:|---:|---:|---|---|
| 基础串行 | 4 | 4 | 4 | 1203 / 1765 / 1765 | trial-72831dd048550251 |
| 2 并发 | 8 | 8 | 5 | 1593 / 4234 / 4234 | trial-e85f1bf4fe7f8c4d |
| 4 并发 | 12 | 12 | 9 | 1594 / 2360 / 5031 | trial-e8d478e31b22f263 |
| 2 并发复验 | 2 | 2 | 1 | 1718 / 6328 / 6328 | trial-8e0ea946a95dc726 |
| 明确结构后单独复验规划和文案 | 2 | 2 | 2 | 各 3266、1594 | trial-f00d4b9916b7f5c5、trial-ba6355e726f2eb3e |

- 合计 28 次网关提交、28 个成功响应，21 个严格样例通过。所有成功响应均为 `l1_workbuddy`、无回退、无复用，请求 ID 一致。计入最初失败，业务通过率为 75%。19 个文本、中文 JSON、视觉审核、双图识别及参考图样例均通过。初始六图规划 4 个、英文引号文案 3 个未满足完整字段校验。初版只留通过标记，无法倒推具体失败字段，不能排除识图偏差。改用明确结构的提示后各复验一次通过。没有调整生产提示词，也没有降低校验标准。
- 试点用合成彩色包装及随机数字，检测顺序、标签、数量、颜色、任务标识、字段类型和六条不同的规划建议。没有使用 Listingo 用户数据或解析器。真实试点未触发网关确定性引号修复，该路径由离线注入验证。此处的业务通过率不能代替 Listingo 实际业务质量指标。
- 隔离面板 v1.15.3，模型 `cn:glm-5.3-flash`，视觉开启，国内区一个账号，单账号配置 4，无本地容量等待，Sidecar 与网关 WorkBuddy 超时各 120 秒。关闭请求归档、定时任务、全局区、额外模型通道及飞书。试点共三把临时专用密钥，按各自最终累计读数 0.02、0.15、0.02 合计 **0.19** 面板积分，整数余额前后均显示 2651。首 4 次未取得内存尝试明细，后 24 次面板记录 24 次尝试。28 次已低于本轮 30 次提交预算，预留 2 次未再使用。三把临时密钥已撤销，临时进程和配置已清理。真实试点后进一步完善了共享断路、请求头转发及图片线程上限，最终版本复跑离线验证，未追加真实调用。
- 本轮没有真实多账号、持续一小时、生产联调或真实飞书送达验证。

## 账号和并发

国内区以 Sidecar `pool.max_in_flight` 限制单账号，`pool.max_in_flight_global` 是国际区单账号参数。本机这两项恰好都为 4。网关物理总上限由 `WORKBUDDY_MAX_CONCURRENCY` 控制，专用子上限由 `LISTINGO_MAX_CONCURRENCY` 控制。授权账号池由 Sidecar 选择，账号增加后不会自动提高网关配置。

| 要验证的上限 | 每个账号获准且实际能承担 4 并发时 | 如果每个账号只稳定承担 2 并发 |
|---|---|---|
| 2、4 | 1 个 | 分别 1、2 个 |
| 6、8 | 至少 2 个 | 分别 3、4 个 |
| 12 | 至少 3 个 | 6 个 |

首次验证 6 前，优先为同一授权分组准备第二个合资格账号。探索 12，或要求一个账号下线后仍有 8 个名额时，才需提前准备第三个。只使用已获准用于该工作负载的账号，平台、分组、模型和积分限制优先。不得把账号数乘以配置值当成实测容量。

## 两端分工和配置

- Listingo 保管业务状态，执行接单、会员排序、普通任务优先、托管暂停及空闲 30 秒恢复、延迟回队和 MoLink 生图。普通任务预留 1 位只由 Listingo 扣一次。全局 2、4、6、8 时，托管最多 1、3、5、7。
- 网关只处理一次推理。单进程内所有 WorkBuddy 请求共享上限，专用额度和凭证故障独立隔离。两端都有并发保护，前者决定业务派发，后者防止超过上游实际承载。两端都要关闭 Listingo 的付费绕行，网关无法阻止业务直接调用其他 Provider。
- 在 Sidecar 面板创建独立客户端密钥，指定国内区授权组、精确模型白名单和日或总额度，限定 WorkBuddy，核对无外部模型重写。建议同时设置请求次数和积分限制，后结算积分在并发时可能有在途差额。禁用额外推理任务和请求归档，容量等待设为 0s。网关不重试，Sidecar 仍可能执行自身的凭证刷新等内部操作。
- 复制配置模板中的三个 Listingo 变量到目标隔离环境。普通客户端、管理员、Sidecar 通用密钥继续独立配置。不能把专用客户端密钥放进 `GATEWAY_API_KEYS`。只向 Listingo 后端交付专用网关客户端密钥。管理凭证不得下发给浏览器或写入业务请求。

```dotenv
LISTINGO_API_KEYS=<独立随机客户端密钥，轮换期可用逗号分隔>
LISTINGO_WORKBUDDY_API_KEY=<受限的Sidecar客户端密钥>
LISTINGO_MAX_CONCURRENCY=2
WORKBUDDY_ENABLED=true
WORKBUDDY_MAX_CONCURRENCY=2
WORKBUDDY_MODEL=cn:glm-5.3-flash
WORKBUDDY_SUPPORTS_VISION=true
WORKBUDDY_TIMEOUT_SECONDS=120
GATEWAY_TOTAL_TIMEOUT=210
```

上例为从 2 起步的隔离配置。共享部署保留普通客户端原有物理总量、路由与付费选项。未设置专用客户端密钥时不开放入口，设置了入口但缺少专用 Sidecar 密钥时返回不可用。认证失效后修复或轮换凭证并重启网关。使用单个 Uvicorn worker 和单网关副本。多进程会把内存限额放大。

## 对接接口

- `GET /v1/models` 仅向专用凭证公布 `doubao-workbuddy-only`。沿用非流式 `POST /v1/chat/completions`，客户端超时 225 秒。支持文本、中文 JSON 对象和多图。请求体 32 MiB，至多 8 张图，每张至多 8 MiB、3200 万像素。
- Listingo 服务端设置 `X-Tenant-ID` 为稳定、不含个人信息的租户标识，不直接信任前端输入。使用 `X-Request-ID` 传追踪标识。两者均接受 1–128 个 ASCII 字母、数字、点、下划线、冒号和短横线。非法或缺失请求 ID 由网关重新生成。缺少合法租户标识时，专用请求关闭复用。
- 只有同一凭证、同一租户、完全相同的请求体才合并在途执行或复用 120 秒内的成功结果。沿用 64 项窗口和 256 Ki 字符的单条缓存上限。不同追踪 ID 不改变复用键，合并请求的上游追踪 ID 取首次执行者，响应回显各自的 ID。专用失败不做完成缓存。
- 成功头包含 `X-Gateway-Upstream: l1_workbuddy`、`X-Gateway-Reused: true|false`、`X-Gateway-JSON-Repair: none|json_repair`、`X-Gateway-Fallback-Reason: none`、`X-Gateway-Latency-Ms` 和 `X-Request-ID`。判断修复时检查值，不能只检查头是否存在。

| HTTP | error.code | 处理 |
|---|---|---|
| 401 / 403 | unauthorized / model_not_allowed | 校正网关凭证或模型 |
| 503 | workbuddy_busy | 释放工作位置，按 Retry-After 回队，默认 5 秒 |
| 429 | workbuddy_rate_limited | 按 Retry-After 延迟，默认 30 秒 |
| 429 | workbuddy_quota_exhausted | 暂停并核实额度，不做普通限流重试 |
| 502 | workbuddy_auth_error | 暂停专用凭证，核实授权 |
| 503 | workbuddy_disabled / workbuddy_no_available_account | 核实配置、账号及分组 |
| 503 | workbuddy_model_unavailable / workbuddy_circuit_open | 等待对应模型或通道恢复 |
| 400 / 413 | workbuddy_vision_unsupported / image_too_large 等 | 修正视觉配置或输入 |
| 422 | upstream_content_filtered | 终止对应步骤 |
| 502 | invalid_json / workbuddy_invalid_response | 由业务决定是否重新规划 |
| 502 / 503 / 504 | workbuddy_network_error / workbuddy_unavailable / workbuddy_timeout 或 request_timeout | 有限退避并保留原始追踪标识 |

## 管理和告警

管理令牌访问 `GET /admin/capacity`。只读，查询不会发起模型调用。返回 `channels.workbuddy`、`channels.listingo`、`channels.trae`、`channels.web`、`channels.official` 及网关汇总。Listingo 为 WorkBuddy 的子集，禁止将二者相加。以下节选为模拟恢复后的示意。

```json
{
  "channels": {
    "listingo": {
      "enabled": true, "supports_vision": true,
      "max_concurrency": 2, "effective_limit": 2,
      "in_flight": 0, "available": 2, "executing": 0,
      "text_available": 2, "vision_available": 2,
      "circuit": "closed", "recovery_at": null, "paid_fallbacks": 0,
      "quota": {"known": false, "updated_at": null, "daily": null, "total": null, "balance": null}
    }
  }
}
```

- `effective_limit` 是配置交集，`available` 为当前可接收的网关名额，未扣除其他系统直接访问 Sidecar 的占用。按模态读取可用量。官方通道未配置并发上限时返回 null。时间戳为 Unix 秒。
- `minutes` 与 `last_hour` 覆盖当前及之前 59 个自然分钟，省略没有事件的历史分桶。统计随进程重启清零。通道 `executions` 按实际派发统计，`successes` 为有效完成量，`success_rate` 为 0–1，耗时为毫秒。复用、拒绝和探测不增加上游执行次数。网关汇总另含预处理和本地失败。长期趋势仍使用 SQLite 日统计。
- 共享监控卷并运行新版单实例监控。巡检从面板按专用密钥及分组计算额度，`daily`、`total` 分别提供请求、token 和积分的 limit/used/remaining，未设限返回 null。余额是符合条件的组内账号面板读数。监控未启用、失败或超过 600 秒未更新时返回未知。`WORKBUDDY_MONITOR_UID` 留空或设为 `*` 时自动巡检全部绑定账号，首次发现即按开关签到并处理成长任务。旧配置指定 UID 时仍只处理该账号。签到范围与业务密钥的授权分组分别配置。
- 业务故障由现有约 3 秒轮询通知。普通满槽不触发严重告警。授权、额度、无账号、异常路由、连续限流和熔断进入告警流程，沿用 6 小时重复抑制及恢复通知。若告警进程或飞书不可用，无法保证送达。

## 验收与放量

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m scripts.benchmark_listingo --output data/benchmarks/offline-new.jsonl
```

离线脚本默认不会联系真实上游。使用新文件名防止覆盖。真实模式须另获授权，在隔离环境导出受限密钥、面板令牌、模型、视觉、两个并发配置及 Sidecar 地址。使用 `--live --levels 2 4 6 8 12 --budget 164` 做分档，验证目标档持续容量时单独用 `--live --levels 8 --seconds 3600 --budget <已批准的次数>`，同时提供独立 `--output`。次数预算包括失败，达到预算会停止，未满 3600 秒不得判为通过。该脚本仅测试独立进程内网关和指定 Sidecar，不替代网络和真实 Listingo 解析器联调。

| 离线项目 | 结果 |
|---|---|
| 自动化回归 | 原有 80 项和新增 32 项全部通过，Starlette 测试依赖有一条弃用提示 |
| 2、4、6、8、12 档 | 执行峰值分别达到对应档，28、28、28、32、48 个样例全部通过，满槽另测 |
| 100 个模拟订单 | 每单 7 个混合步骤，700 次全部通过，峰值 6，结束占位 0 |
| 60 分钟加速模拟 | 225 批 × 6，每批推进虚拟时钟 16 秒，1350 次完成，192 次 JSON 修复，耗时约 25 秒。缓存最多 64 项，结束占位 0，Python 跟踪峰值约 2 MiB。不能据此判定一小时真实稳定性或排除长时泄漏 |
| 故障注入 | 满槽 503/5 秒，限流 429/30 秒，无账号后容量降至 0，测试冷却 1 秒后恢复到 2，额度耗尽重新关闭。付费上游调用为零 |

本机原始证据位于项目内 `data/benchmarks/`，不提交到 Git。真实样本见 `listingo-pilot-v1.jsonl`，最后两行标记 explicit_schema。离线结果为 `listingo-release-v1.jsonl`，完整容量样例为 `listingo-capacity-sample.json`，故障序列为 `listingo-faults.json`。

## 切换与回滚

1. 保存网关与监控旧镜像摘要、受控配置副本、监控卷备份及当前路由。保留旧配置密钥隔离，禁止把凭证写进日志或报告。
2. 先更新隔离环境，确认专用密钥只见定向模型，官方和自动模型返回 403，模拟故障无付费调用。检查 Sidecar 的账号组、实际白名单、在线数、积分和等待策略。
3. Listingo 端单独切换新凭证及定向模型，并确认无直接付费备用 Provider。先按 2 灰度，逐档检查实际执行重叠、成功率、P95、解析率、串图、额度与回退。6–8 公测前要求真实持续一小时，实际有效并发至少 6、技术成功率至少 98%、零错配、跨租户复用和付费回退。只达到峰值不放量。
4. 回滚先暂停新增派发，排空在途请求，降低专用上限或恢复已验证的隔离版本。旧版缺乏专用白名单时撤销专用入口，禁止把专用密钥放回普通列表。旧监控不识别新事件，保留新版监控或恢复配套旧卷备份。用定向模型和禁用模型分别复核，无法保证隔离时维持不可用。
