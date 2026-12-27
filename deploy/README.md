# k8smanager 部署说明（HA-INFRA）

> 平台自身跑在容器里、由 `worker` 执行 kubeasz 安装时，必须先满足镜像与宿主的前置条件
> （ansible 集合、`/usr/bin/python3`、载体 bin 预置、离线包、节点策略路由等）。
> 完整清单与常见报错对照见 [docs/CONTAINERIZED-DEPLOY.md](../docs/CONTAINERIZED-DEPLOY.md)。

## 组成

| 服务 | 作用 | 说明 |
|---|---|---|
| `frontend` | nginx：托管 SPA + 反代 | `/api`、`/ws`（Pod exec/日志/机器 SSH 走 WebSocket 升级）、`/uploads` |
| `app` | Daphne：HTTP + WebSocket | `DJANGO_DEBUG=false`，SPA 由 nginx 托管（上游默认必须开 DEBUG 才能托管 SPA） |
| `worker` | `manage.py run_deploy_worker` | 部署状态机常驻进程；生产关闭 `K8S_DEPLOY_AUTOSTART_WORKER` |
| `registry-import` | `--profile tools` 一次性工具 | 离线镜像导入（走 crane，不需要 docker.sock） |

## 构建

HA-INFRA 无外网，基础镜像已在私有仓库：

- `registry.example.com/opic/base/python:3.12-slim`
- `registry.example.com/opic/base/nginx:1.27-alpine`

```bash
# 构建上下文（后端）：backend/ + deploy/Dockerfile.backend + bin/crane（crane 可从 go-containerregistry 发行版取）
docker build --network host --build-arg HTTPS_PROXY=http://<proxy>:80 \
  -f deploy/Dockerfile.backend -t registry.example.com/opic/k8smanager:<tag> .

# 前端：先在带 Node 的机器 npm run build，再把 dist/ + deploy/nginx.conf 打进去
docker build -t registry.example.com/opic/k8smanager-frontend:<tag> frontend-context/
```

## 运行

```bash
cd /opt/opic/apps/k8smanager      # docker-compose.yml + .env（.env 权限 600）
docker compose up -d
docker compose ps
```

`.env` 必填：`IMAGE_APP`、`IMAGE_FRONTEND`；私有仓库相关见 [docs/PRIVATE-REGISTRY.md](../docs/PRIVATE-REGISTRY.md)。

数据卷：`k8smanager-data`（SQLite）、`k8smanager-state`（部署工作区/kubeasz/clusters）、`k8smanager-uploads`（上传文件）。

## 入口（Traefik file provider）

- 容器所在节点（`.141`）：`deploy/traefik-k8smanager.yml` → `http://k8smanager-frontend:80`
- 其它节点（`.133/.134`）：SNI passthrough 到 `.141:443`（与 `ops` 站点同一套做法）
- 目录：`/opt/opic/opic-deploy/configs/traefik/dynamic/`

## 首次启动

镜像内自带上游种子库（`/app/db.sqlite3`，含 `admin/admin123`）。数据卷为空时由 compose 的
初始化流程导入；`DJANGO_DB_PATH=/app/data/db.sqlite3` 指向挂载卷，重建镜像不丢库。

> 平台默认开启滑块验证码（`captcha_enabled/slider_captcha_enabled`），
> 因此 `curl` 直接调 `/api/v1/auth/login` 会返回「请输入验证码」——这是预期行为。

## 排障

| 现象 | 处理 |
|---|---|
| 容器内访问私有仓库 500/EOF | 内网 DNS 可能解析错；用 `REGISTRY_PIN_IP`（compose 的 `extra_hosts`）钉住真实 VIP |
| `import-offline` 报 crane 缺失 | 镜像需内置 `bin/crane`（`K8S_DEPLOY_CRANE_PATH` 可覆盖路径） |
| 登录 400「请输入验证码」 | 正常：滑块验证码开启，浏览器登录即可 |
