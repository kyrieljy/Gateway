# ModelGateway 接入 Listingo 与上线

## 本机接入

Listingo 的 Provider 变更见 [接入补丁](listingo-provider.patch)。新条目默认禁用，保留管理员设置的地址、模型、主备标记和配置。初始地址为 `http://127.0.0.1:8787/v1/chat/completions`，模型为 `doubao-gateway`。如果 Listingo 本机后端在容器内，使用容器能访问的地址。

1. 在 Listingo 后端加载已应用的补丁后，打开 `http://127.0.0.1:5173/admin/providers`。现有 Provider 显示为 Doubao Gateway。填入网关 API Key 后运行连通测试。生产前第一次完整验证应包含真实文本、多图、内容安全拒绝和长 JSON。
2. 保留当前 LLM 路由顺序和备用项。验证通过后，将网关设为 `llm.primary`，将原胜算云主模型设为 `llm.backup1`。保存后重启 Listingo，复查地址和路由排序。
3. 关闭网关并用一个测试任务确认原胜算云接管。手动恢复旧主路由并通过一条任务验证回滚，再恢复待发布的路由配置。

## Ubuntu 预检与切流

1. 核对现网 Listingo 后端容器和其 Docker 网络，确认生产 Compose 项目名、可用内存和容器到方舟的连通性。保存当前路由、后端镜像和覆盖配置。将网关单独部署到 `/opt/doubao-gateway`。
2. 在服务器的 `.env` 设置经核实的 `LISTINGO_NETWORK`、两个独立网关令牌及已开通的方舟 Key/模型。将网页选择器放在 `data/doubao-selectors.json`。先用 `L1_ENABLED=false` 启动，验收 L2 和维护流程。
3. 执行 `docker compose config --quiet`，再执行 `docker compose up -d --build doubao-gateway`。从 Listingo 后端容器访问 `http://doubao-gateway:8787/health`。Compose 只通过共享网络提供 API。容器灰度观察 CPU、内存、重启和调用耗时。
4. 完成扫码后设置 `L1_ENABLED=true`，重建网关。分别从 Listingo 后端验收 `doubao-web-only`、`doubao-official-only`，再验收 `doubao-gateway` 的溢出与回滚。通过后才配置生产 `llm.primary` 为网关，完整端点为 `http://doubao-gateway:8787/v1/chat/completions`。
5. 切换后看 Listingo 的任务成功率、长请求耗时，以及网关 `/status` 的 L1 成功率、降级原因和 L2 用量。L1 单独退化时，设 `L1_ENABLED=false` 并重建网关。网关故障或任务表现退化时，把原胜算云恢复为主路由并复查测试任务。

## 人工扫码维护

维护容器只在 Linux 上运行。每次续期先设 `L1_ENABLED=false` 并执行 `docker compose up -d --force-recreate doubao-gateway`，释放共享 Profile。此时网关服务继续走已通过验收的 L2。

在服务器终端执行 `docker compose --profile maintenance run --rm browser-login`。从本机另开 SSH 隧道，转发本机 6080 到服务器的 `127.0.0.1:6080`。通过隧道浏览 `http://127.0.0.1:6080/vnc.html`，完成人工登录后回到维护终端按 Enter。VNC 与 noVNC 均绑定服务器回环，维护完成即随容器退出。

确认维护容器已退出后恢复 `L1_ENABLED=true` 并重建网关。从共享网络发起管理员 `POST /admin/circuit/reset`。探活及 `doubao-web-only` 冒烟通过后恢复网页优先。
