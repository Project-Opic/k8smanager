# 容器化部署（平台自身跑在容器里）前置条件与排障

> 适用：平台以 `deploy/docker-compose.yml` 部署，`app`/`worker` 都在容器内，
> 由 `worker` 在**容器里**执行 `ansible-playbook` 完成 kubeasz 安装。
> 本文记录这套形态必须满足的条件，以及真实部署中踩到的问题与修法
> （验证集群：kubeasz 3.7.1 + Kubernetes 1.36.6 + Cilium 1.17.4，3 台 Ubuntu 22.04）。

## 1. 镜像必须自带的东西

kubeasz 的控制机就是 `worker` 容器，所以下面这些不能依赖宿主机：

| 依赖 | 为什么 | 落地方式 |
|---|---|---|
| `python3` 在 `/usr/bin/python3` | kubeasz inventory 钉死 `ansible_python_interpreter`，且 `connection: local` 的任务在平台机执行；预检会校验该路径 | 镜像内软链 `/usr/local/bin/python3` → `/usr/bin/python3` |
| `ansible-playbook`（ansible-core） | `ezctl` 直接调用 | `pip install ansible-core>=2.16,<2.17` |
| ansible 集合 `community.general` / `ansible.posix` / `community.crypto` | kubeasz 角色用**短模块名**（`pam_limits`、`sysctl`、`mount`、`openssl_*`）；缺集合时 playbook 在**解析阶段**就报 `couldn't resolve module/action`，即使该角色被 `when` 跳过也失败 | `ansible-galaxy collection install … -p /usr/share/ansible/collections` |
| `openssh-client` / `sshpass` | ansible 默认走 OpenSSH 客户端 | `apt-get install` |
| `docker` CLI + `docker.sock` | 载体镜像（kubeasz-k8s-bin / ext-bin）原本用 `docker run` 解出二进制 | 镜像内 docker CLI，worker 挂 `/var/run/docker.sock`；或改用下面的「预置 bin 目录」 |
| `crane` | 离线镜像导入 / 私有仓库推送，不依赖 docker daemon 与 TLS | 镜像内 `/usr/local/bin/crane` |

## 2. kubeasz 运行环境（bin 目录）三种来源

优先级从高到低：

1. **预置目录**（推荐，离线/无 docker 环境）：`K8S_DEPLOY_CARRIER_BIN_DIR=/data/carrier-bin`，
   把 `kubelet/kubectl/etcdctl/crictl/helm/containerd…` 放到宿主机目录挂进容器即可；
   平台会直接铺进 `<kubeasz_root>/bin` 并写标记，不碰 OSS、不跑 docker。
   - 注意：目录里可能有 busybox 的**悬空符号链接**，平台按符号链接原样重建。
2. **本机已有载体镜像**：`docker image inspect` 命中即跳过下载（离线、未启用 OSS 也能用）。
3. **OSS 清单 + 载体 tar**：`manifest.image_archives` 里要有 `easzlab/kubeasz-k8s-bin:<K8S_BIN_VER>` 与
   `easzlab/kubeasz-ext-bin:<EXT_BIN_VER>`；版本取自源码树 `ezdown` 的变量。

## 3. 源码包与系统包

- **源码包必须是 LF**：Windows 工作副本打出来的 tar 带 CRLF 会让 `ezctl` 报
  `$'\r': command not found`、`syntax error near unexpected token`。
  打包时排除 `.git`，从 Linux 上的原始树打。
- 源码包建议带 `down/packages/<os_token>.tgz`（`ubuntu_22.tgz`、`rocky_8.tgz`…）。
  平台编译时若发现对应离线包，会自动把 `INSTALL_SOURCE` 从 `online` 切成 `offline`；
  内网 apt/yum 源常不可达，这层兜底很关键。
- 制品源结构：`<local>/releases/<ver>/{manifest.json,source/kubeasz-<ver>.tar.gz}`。

## 4. 目标节点前置（kubeasz 之外还要人工看一眼）

| 项 | 说明 |
|---|---|
| 私有仓库解析 | 内网 DNS 可能把仓库域名解析错，节点 `/etc/hosts` 钉真实 VIP；`curl -sk https://<repo>/v2/` 期望 401 |
| 策略路由（多网卡主机常见） | 若存在 `ip rule from <本机IP> lookup N`，务必给该表补 `ip route replace local <本机IP>/32 dev lo table N`，否则**本机访问自身 IP 会被发往网关**（`EHOSTUNREACH`），etcd/apiserver 自连与 kubectl 全失败。建议做成 systemd oneshot 开机执行。只加路由，不改网卡地址/网关 |
| swap / ufw / 模块 | `swapoff -a`、停 ufw（否则 2379/2380/6443/10250 被挡）、加载 `br_netfilter`/`overlay` 并写 `sysctl.d` |
| 时钟 | 节点与平台机偏差 ≤ 2s，否则证书与 etcd 选主异常 |

## 5. 常见报错对照表

| 报错 | 根因 | 处理 |
|---|---|---|
| `预检：inventory 里钉的 ansible_python_interpreter 是 /usr/bin/python3，但平台机上没有这个路径` | 镜像 python 在 `/usr/local/bin` | 镜像内建软链（已内置） |
| `ezctl: line 4: $'\r': command not found` | 源码包 CRLF | 换 LF 源码包 |
| `couldn't resolve module/action 'pam_limits'` | 缺 `community.general` | 镜像装集合（已内置） |
| `carrier_artifact_missing` | 清单没有载体条目且本机无镜像 | 预置 `CARRIER_BIN_DIR`，或补清单+预加载镜像 |
| `carrier_source_unavailable：OSS 存储未启用` | 旧实现无条件建 OSS 客户端 | 已改为懒加载：本机有镜像/预置目录时不碰 OSS |
| `01.prepare` 里 apt 联 archive.ubuntu.com 超时 | 内网无外网且未走离线 | 源码包带 `down/packages`，自动 `offline` |
| 网卡检查 `网卡 eth0 在节点上不存在` | bond + VLAN 设备名是 `bond0.1113@bond0` | 网口字段可留空（按节点 IP 自动识别）或填 `bond0.1113` |
| `SSH 登录被拒绝：用户名或密码不正确` | 机器管理里该节点密码与真实 root 密码不一致（预检走密码认证） | 在「机器管理」重填密码；部署本身走密钥，不要只配免密就以为预检能过 |
| `/etc/kubeasz` 重建后丢 bin | 根目录不是卷，容器重建即丢 | 用 `CARRIER_BIN_DIR` 预置，部署时自动重铺 |

## 6. 一次成功部署的实际耗时（参考）

21 个阶段、3 台 Ubuntu 22.04（96C/755G）约 **7.5 分钟**：

```
artifacts → kubeasz-home → credentials → compile → preflight → node-hostname →
cluster-init → images → 01.prepare → node-path → node-kubeconfig → 02.etcd →
03.runtime → 04.kube-master → 05.kube-node → 06.network → 07.addons →
lb-shared-prep → 10.ex-lb → lb-tuning → cleanup-containers → register
```

结果：3 节点 Ready（v1.36.6/containerd 2.3.7）、Cilium 3 agent + operator、
CoreDNS 2/2、metrics-server 1/1；测试 Pod 从私有仓库拉镜像并解析集群 DNS 正常。

## 7. 离线介质：同步与校验

介质口径与 kubeasz 的 `ezdown` 一致，由 `kubeasz_media` 统一管理：

| 类别 | ezdown 等价物 | 平台位置 |
|---|---|---|
| 源码包 | 上游 release / codeload | `releases/<ver>/source/kubeasz-<ver>.tar.gz` |
| 系统包 | `ezdown -P <os>` | `releases/<ver>/packages/<os>.tgz`（从 `easzlab/kubeasz-sys-pkg:<ver>_<os>` 抽出） |
| 镜像 | `ezdown -D` / `-X <plugin>` | 私有仓库 `<pull_prefix>/<image>` |
| 载体 | `get_k8s_bin` / `get_ext_bin` | 私有仓库 `easzlab/kubeasz-{k8s,ext}-bin:<tag>` |

```bash
# 只读校验：源码/系统包/镜像/载体是否齐全（逐个 crane digest 核对）
python manage.py kubeasz_media verify --release 3.7.1
python manage.py kubeasz_media verify --release 3.6.7 --skip-images   # 快速模式

# 补齐缺失：源码（走 HTTPS_PROXY）、系统包（crane export）、镜像与载体（crane copy）
python manage.py kubeasz_media sync --release 3.6.7 --systems ubuntu_22,rocky_8
```

平台设置 → 基础配置 → 私有镜像仓库 卡片底部也有「校验介质 / 补齐介质」按钮，
对应接口 `POST /api/v1/k8s/config/media`（`action=verify|sync`）。

校验会给出硬失败项（缺源码、缺系统包、缺镜像、缺清单、`ezctl` 为 CRLF、源码 sha256 与清单不符）
与提示项（清单版本与源码声明不一致、sys-pkg 版本回退、源码包含 `.git`）。
**推荐在每次部署前跑一次 `verify`**，尤其是新增 kubeasz 版本或切换操作系统时。
