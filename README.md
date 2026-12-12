# ModelGateway · 模型网关

ModelGateway 是独立的多上游模型网关，提供非流式 OpenAI 兼容接口。默认模型 `doubao-gateway` 在已配置的 WorkBuddy、Trae、豆包网页 Profile 池和方舟之间路由。WorkBuddy、Trae 和方舟默认关闭。

现有客户端继续使用 `doubao-gateway` 等 API 模型 ID。部署命令中的 Compose 服务名仍为 `doubao-gateway`。

## Windows 本机

需要 Python 3.11。当前工作区已有 `.venv` 和本地 `.env` 可直接使用。全新工作区可用以下命令初始化。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

在 `.env` 填写不同的 `GATEWAY_API_KEYS` 和 `GATEWAY_ADMIN_TOKEN`。准备好网页 Profile 和选择器后再开启 `L1_ENABLED`。方舟联调还需 `L2_FALLBACK_ENABLED=true` 和已开通多图及 JSON 输出能力的 Key 和模型。

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m scripts.smoke_ark
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787 --workers 1
```

冒烟脚本通过网关发送两次真实方舟请求，使用生成的纯色图片，输出请求 ID 和耗时。方舟可能按调用计费。

| 接口 | Bearer 令牌 |
| --- | --- |
| `GET /health` | 无 |
| `POST /v1/chat/completions`、`GET /v1/models` | 网关密钥 |
| `GET /status`、`POST /admin/circuit/reset`、`POST /admin/trae/probe`、`POST /admin/workbuddy/probe` | 管理令牌 |

可用定向模型为 `doubao-official-only`、`doubao-web-only`、`doubao-trae-only` 和 `doubao-workbuddy-only`。自动路由在启用方舟且配置完整时，可因上游满槽、不可用、鉴权错误、限流、超时或非法 JSON 回退至方舟。内容过滤直接返回。请求上限为 32 MiB，最多 8 张图片，单图最多 8 MiB 和 3200 万像素。图片须为 Base64 PNG、JPEG 或 WebP。JSON 模式要求完整对象，裸双引号转义成功后返回 `X-Gateway-JSON-Repair`。状态和统计保存在单进程内存中。

网关总预算为 210 秒，网页、WorkBuddy、Trae 和方舟的单次上限分别为 150、120、120 和 55 秒。自动路由为每个后续候选预留最多 30 秒。Listingo 单次调用网关设为 225 秒。相同密钥和请求体共享执行中的自动路由，近期结果可在 120 秒内复用。成功复用时返回 `X-Gateway-Reused: true`。成功走网页时，`X-Gateway-Profile` 返回 Profile ID。

## WorkBuddy 通道

Windows 试点使用通过发布包 SHA-256 校验的 WorkBuddy2API Panel v1.15.3，配置和授权数据放在 `data/workbuddy-sidecar/`。面板只绑定 `127.0.0.1:7863`。在面板授权国内区账号后，创建只允许指定账号分组和验收模型的客户端密钥。

本机重启时以 `data/workbuddy-sidecar` 为工作目录，运行其中固定版本的 `wb2api.exe -config config.json`，使账号和数据目录继续指向本项目。

隔离试点设 `WORKBUDDY_ENABLED=true`，填写 `WORKBUDDY_BASE_URL`、`WORKBUDDY_API_KEY` 和目录中实测可用的 `WORKBUDDY_MODEL`。管理员可调用 `POST /admin/workbuddy/probe` 核对账号健康、目录及文本推理。`WORKBUDDY_SUPPORTS_VISION` 控制图片候选，`WORKBUDDY_VISION_MODEL` 可单独指定带图模型。带图资格须经过两张合成图的文字、颜色和数量验证。

默认策略下纯文本优先级为 WorkBuddy → Trae → Web，带图为 Web → WorkBuddy → Trae。关闭的通道与未启用视觉的 HTTP 通道会从相应请求中跳过。要让带图也优先 WorkBuddy，使用 `ROUTING_POLICY=workbuddy_first`。方舟开启且配置完整时排在最后。

Compose 可使用 `docker compose -f docker-compose.yml -f deploy/workbuddy.compose.yml`。配置固定标签或摘要 `WORKBUDDY_SIDECAR_IMAGE`，容器间使用 `WORKBUDDY_BASE_URL=http://workbuddy2api:7863`。授权前在 Sidecar 配置关闭自动任务、更新检查和请求正文归档，统一 Sidecar 与网关的并发上限。

可运行 `python -m scripts.verify_listingo_contract --standalone --live-url http://127.0.0.1:8787 --model doubao-workbuddy-only --pilot-output data/workbuddy-pilot.jsonl` 执行独立验收。

## Trae 通道

Windows 本机可使用项目自己的 Python 运行固定版本 Trae2API-Hub v1.9.0。将发布源码解包到 `data/trae-sidecar/trae2api-hub-1.9.0` 后，执行 `python -m scripts.run_trae_sidecar_local`。面板监听 `127.0.0.1:8791`，账号、API Key、用量与面板密码保存在本工作区的 `data/trae-sidecar` 内。添加账号时使用浏览器 OAuth。

1. 为本机独立试点准备经过授权的 Trae 国内版账号。Compose 部署时为 `TRAE_SIDECAR_IMAGE` 设置明确的镜像版本或摘要。先启动 Sidecar 完成面板授权，固定网关 API Key 到 CN 出口并关闭自动换模型和换区。
   ```sh
   docker compose -f docker-compose.yml -f deploy/trae.compose.yml up -d trae2api-hub
   ```
2. 在 `.env` 设置 `TRAE_ENABLED=true`、`TRAE_API_KEY` 和目录中实际可用的 `TRAE_MODEL`。Compose 内使用 `TRAE_BASE_URL=http://trae2api-hub:8791`，宿主机网关调试用 `http://127.0.0.1:8791`。启用后先用管理令牌调用 `POST /admin/trae/probe`，核对国内区目录和实际推理。
3. WorkBuddy 关闭时，默认纯文本优先 Trae，带图优先 Web。可用 `ROUTING_POLICY=trae_first` 或 `web_first` 调整偏好。先在隔离试点用 `TRAE_SUPPORTS_VISION=true` 验证带图定向请求，确认事实与业务契约后才对正式网关开视觉。真实带图七图策划在视觉通过前走 Web。原生 JSON 验证后可开启 `TRAE_NATIVE_JSON=true`。关闭 `TRAE_ENABLED` 并重启网关可撤回 Trae 流量。

以下命令使用本项目自带的样例先验收两张合成商品图，再各发 8 条独立七图策划请求，分别测试串行、2 并发和 4 并发。用 `--meta-prompt` 可提供本项目内的自定义提示词。使用 Web 定向模型和不同输出路径可对照。要验证 4 个实际 Trae 槽位，先在隔离试点将 `TRAE_MAX_CONCURRENCY` 设为 4。

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_listingo_contract --standalone --live-url http://127.0.0.1:8787 --model doubao-trae-only --pilot-output data/trae-pilot.jsonl
```

故障演练时暂时关闭试点的方舟回退，确保 Web 有空余槽位。停掉试点 Sidecar 后向默认模型发送三条不同的纯文本请求。检查首条响应的回退原因和第三条后的 Trae 熔断状态。重启 Sidecar 后用管理员探测检查恢复。方舟回退可用离线回归验证，真实调用按方舟账单计费。

## 离线 Listingo 契约验收

需安装 Chrome。亦可省略 `--browser-channel chrome` 并先用 `python -m playwright install chromium` 安装 Playwright Chromium。脚本使用独立临时 Profile、模拟页面和模拟方舟，直接复用指定 Listingo 源码中的业务解析器。

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_listingo_contract --browser-channel chrome --listingo-root "$env:USERPROFILE/Documents/listingo"
```

## 网页通道

确认允许自动化后，在 `.env` 设置 `L1_WEB_AUTHORIZED=true`。本机已有 Chrome 时可设 `L1_BROWSER_CHANNEL=chrome`。首次登录或续期前关闭占用该 Profile 的网关浏览器，执行 `python -m scripts.login_local` 并人工登录。生产维护流程见下方部署手册。

根据实际页面填充 `data/doubao-selectors.json`，将 [夹具选择器](fixtures/selectors.json) 作为字段格式示例。每个输入和操作选择器应只匹配一个目标。`assistant_content` 与 `message_complete` 相对于最后一条助手消息。完成标记应只在该条消息生成完毕时可见。`uploaded_image` 只匹配已上传就绪的预览。登录、验证、限流和内容拒绝选择器应匹配对应的界面状态。确认 `doubao-web-only` 通过文本、多图和长提示词后，再用默认模型接流。网页通道的温度与令牌上限取决于页面提供的能力。

启动后可给验证脚本附加 `--live-url http://127.0.0.1:8787`，依次验收网页版专用路由和方舟专用路由。暂未开通方舟时，追加 `--model doubao-web-only`，只验收网页版。该模式会发起真实请求。

### 多 Profile 与槽位

兼容 `L1_PROFILE_DIR`，其默认 Profile ID 为 `default`。用 `L1_SLOTS` 设置单 Profile 槽数。多 Profile 通过 `L1_PROFILES_FILE` 指向 JSON 文件，条目如下，目录相对该文件。

```json
[
  {"id": "default", "directory": "browser_profile", "slots": 2},
  {"id": "secondary", "directory": "browser_profile_secondary", "slots": 1}
]
```

单 Uvicorn worker 管理全部槽位。每个账号使用独立授权、独立 Profile。包含多个 Profile 时，为登录脚本指定 `--profile-id`。用 `POST /admin/circuit/pause?profile_id=secondary` 暂停空闲 Profile 并释放登录目录。人工登录后用 `POST /admin/circuit/reset?profile_id=secondary` 探活恢复。站点级限制选择器 `site_limited` 只填写已核实为服务范围的提示。发生站点级限制后，使用 `reset?profile_id=default&site=true` 探活恢复全池。

压测在进程内载入网关，复用真实网页适配器。运行前释放专用 Profile。用 `python -m scripts.benchmark_web_pool --output data/benchmarks/comparison.jsonl` 对比 1 槽与 2 槽。双账号实测追加 `--dual-profiles data/profiles-dual.json` 并使用另一个输出文件。压测只读取提示词文件和校验器源码，不访问 Listingo 数据库。等待耗时由压测脚本记录。

独立网关压测可加 `--workload text`。该模式只发纯文本，并校验任务标识和正文是否返回，以验证并发、等待与串线。它不读取 Listingo 文件，也不启用 JSON 对象校验。保留默认的 `listingo` 模式用于七图质量验收，两种吞吐结果分开比较。

用 `--workload product-vision --slots 2 --rounds 1` 测试双槽商品识图。每个请求附三张合成商品图，校验 ProductFacts、SKU 数量、图中颜色和请求标识。双账号压测可以加 `--dual-slots 2`，让两个 Profile 各分配两条并发请求。如果需要定位 JSON 语法问题，用 `--raw-json-output` 为合成样例单独保存网页回复，生产网关默认不记录回复正文。

## Listingo 接入与部署

见 [上线与回滚手册](deploy/README.md)。
