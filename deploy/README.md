# ModelGateway 接入 Listingo 与上线

## Listingo 专线

当前接入、部署核验及回滚以 [V3 三级容灾交接](listingo-v3.md) 为准。专用密钥只访问网关，普通任务使用 `doubao-listingo-resilient`，托管及辅助任务使用 `doubao-workbuddy-only`。客户端不配置其他 LLM 备用。网关不可达时由客户端等待恢复。

[专线基础配置](listingo-v1.md)与[方舟计价和故障证据](listingo-v2.md)仍适用。历史 Provider 补丁和通用模型不用于专线。网关独立部署到 `/opt/doubao-gateway`，按目标环境核实外部 Docker 网络、网关与巡检镜像版本、监控持久卷和资源限制。容器内服务端点为 `http://doubao-gateway:8787/v1/chat/completions`，健康检查为 `/health`。

以下浏览器维护仅用于通用路由，与 Listingo 专线无关。

## 人工扫码维护

维护容器只在 Linux 上运行。每次续期先设 `L1_ENABLED=false` 并执行 `docker compose up -d --force-recreate doubao-gateway`，释放共享 Profile。此时网关服务继续走已通过验收的 L2。

在服务器终端执行 `docker compose --profile maintenance run --rm browser-login`。从本机另开 SSH 隧道，转发本机 6080 到服务器的 `127.0.0.1:6080`。通过隧道浏览 `http://127.0.0.1:6080/vnc.html`，完成人工登录后回到维护终端按 Enter。VNC 与 noVNC 均绑定服务器回环，维护完成即随容器退出。

确认维护容器已退出后恢复 `L1_ENABLED=true` 并重建网关。从共享网络发起管理员 `POST /admin/circuit/reset`。探活及 `doubao-web-only` 冒烟通过后恢复网页优先。
