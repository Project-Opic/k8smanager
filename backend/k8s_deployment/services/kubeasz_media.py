"""按 kubeasz 的 ezdown 口径准备与校验某个版本的离线介质。

介质构成与 `ezdown` 一一对应：

| 类别 | ezdown 对应 | 平台存放位置 |
|---|---|---|
| 源码包 | 上游 release / codeload | `releases/<ver>/source/kubeasz-<ver>.tar.gz` |
| 系统包 | `ezdown -P <os>`（`easzlab/kubeasz-sys-pkg:<SYS_PKG_VER>_<os>`） | `releases/<ver>/packages/<os>.tgz` |
| 镜像 | `ezdown -D` / `-X <plugin>` | 私有仓库 `<pull_prefix>/<image>` |
| 载体 | `get_k8s_bin` / `get_ext_bin` | 私有仓库 `<pull_prefix>/easzlab/kubeasz-{k8s,ext}-bin:<tag>` |

`verify()` 只读校验，`sync()` 负责补齐缺失部分（源码走代理下载、镜像/载体走 crane
registry-to-registry、系统包用 `crane export` 从 sys-pkg 镜像里取），不需要 docker daemon。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from . import artifacts, private_registry

# 上游源码包候选地址（内网走代理时 codeload 通常可达；gitee 作为备用）。
SOURCE_URLS = (
    'https://codeload.github.com/easzlab/kubeasz/tar.gz/refs/tags/{ver}',
    'https://gitee.com/easzlab/kubeasz/repository/archive/{ver}.tar.gz',
)
# sys-pkg 镜像的仓库名（版本号取自 ezdown 的 SYS_PKG_VER）。
SYS_PKG_REPO = 'easzlab/kubeasz-sys-pkg'
# 载体镜像的仓库名（标签取自 ezdown 的 K8S_BIN_VER / EXT_BIN_VER）。
CARRIER_REPOS = {'k8s': 'easzlab/kubeasz-k8s-bin', 'ext': 'easzlab/kubeasz-ext-bin'}


class MediaError(Exception):
    """介质准备/校验过程中的可读错误。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _crane(args, timeout=1800):
    """调用 crane（镜像内已安装），返回 ``(是否成功, 输出)``。"""
    try:
        proc = subprocess.run(
            ['crane'] + list(args), capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        return False, 'crane 未安装'
    except subprocess.TimeoutExpired:
        return False, 'crane 执行超时'
    output = (proc.stdout or '') + (proc.stderr or '')
    return proc.returncode == 0, output.strip()


def _ref(target, image):
    """把清单里的裸镜像名拼成私有仓库里的完整引用。"""
    return f'{target.pull_prefix}/{image}' if target.pull_prefix else image


def _crane_login(target):
    """把平台配置的仓库凭据登记到 crane（推送前必须先登录）。

    返回：返回 ``(是否成功, 说明)``；未配置账号时视为成功（匿名只读场景）。
    """
    if not target.username or not target.password:
        return True, '未配置仓库账号，按匿名处理'
    ok, output = _crane(['auth', 'login', target.host, '--insecure',
                         '-u', target.username, '-p', target.password], timeout=120)
    return ok, output


def media_root(release):
    """返回某个版本的介质目录；本地制品源未配置时返回 None。"""
    root = artifacts.local_root()
    if root is None:
        return None
    return Path(root) / 'releases' / artifacts.clean_version(release)


def packages_dir(release):
    """返回系统包目录（必要时创建）。"""
    root = media_root(release)
    if root is None:
        raise MediaError('local_source_missing', '未配置本地制品源（K8S_DEPLOY_ARTIFACT_LOCAL_DIR）。')
    path = root / 'packages'
    path.mkdir(parents=True, exist_ok=True)
    return path


def source_archive(release):
    """返回该版本的源码包路径（可能不存在）。"""
    existing = artifacts.local_source_archive(release)
    if existing is not None:
        return existing
    root = media_root(release)
    if root is None:
        return None
    version = artifacts.clean_version(release)
    return root / 'source' / f'kubeasz-{version}.tar.gz'


def read_ezdown_variables(archive):
    """从源码包的 ``ezdown`` 里读出组件版本变量。

    参数：`archive` 表示源码包路径。
    返回：返回变量字典，如 ``{'K8S_BIN_VER': 'v1.36.6', 'ciliumVer': '1.17.4', ...}``。
    副作用：读压缩包，不写文件。
    """
    archive = Path(archive)
    if not archive.is_file():
        raise MediaError('source_missing', f'源码包不存在：{archive}')
    with tarfile.open(archive, 'r:*') as tar:
        member = next((m for m in tar.getmembers() if m.name.endswith('/ezdown') or m.name == 'ezdown'), None)
        if member is None:
            raise MediaError('source_invalid', f'{archive.name} 里没有 ezdown')
        text = tar.extractfile(member).read().decode('utf-8', 'ignore')
    variables = {}
    for line in text.splitlines():
        match = re.match(r'^\s*([A-Za-z_][A-Za-z0-9_]*)=["\']?([^"\'\s]+)["\']?\s*$', line)
        if not match:
            continue
        key, value = match.group(1), match.group(2)
        if not ('Ver' in key or key.endswith('_VER') or key.startswith('K8S')):
            continue
        # 命令行解析分支里会出现 ``K8S_BIN_VER=$OPTARG`` 这类赋值，不能当成默认版本；
        # 只认脚本文本里的字面量，且先出现的那条（默认值）优先。
        if '$' in value or '{' in value or key in variables:
            continue
        variables[key] = value
    return variables


def _manifest(release):
    try:
        return artifacts.release_manifest(release)
    except artifacts.ArtifactError:
        return {}


def _write_manifest(release, payload):
    root = media_root(release)
    if root is None:
        raise MediaError('local_source_missing', '未配置本地制品源。')
    root.mkdir(parents=True, exist_ok=True)
    (root / 'manifest.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


def _download(url, destination, timeout=1800):
    """下载 URL 到目标文件（沿用进程环境里的 HTTPS_PROXY）。"""
    proxy = os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy') or ''
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(url, timeout=timeout) as response, open(destination, 'wb') as target:
        shutil.copyfileobj(response, target, length=1024 * 1024)


def sync_source(release):
    """确保源码包存在；缺失时按上游候选地址下载并校验结构。"""
    archive = source_archive(release)
    if archive is not None and Path(archive).is_file() and read_ezdown_variables(archive):
        return {'action': 'skipped', 'path': str(archive)}
    if archive is None:
        raise MediaError('local_source_missing', '未配置本地制品源。')
    archive.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    for template in SOURCE_URLS:
        url = template.format(ver=artifacts.clean_version(release))
        try:
            _download(url, archive)
            read_ezdown_variables(archive)
            return {'action': 'downloaded', 'path': str(archive), 'url': url}
        except Exception as exc:  # noqa: BLE001 - 逐个候选源尝试，失败原因汇总返回
            errors.append(f'{url}: {exc}')
    raise MediaError('source_download_failed', '；'.join(errors) or '下载源码包失败')


def _pick_sys_pkg_tag(target, declared, token):
    """挑出可用的 sys-pkg 镜像标签：优先声明版本，缺失时回退到同系统里已有的最高版本。

    参数：`target` 表示仓库目标；`declared` 表示 ezdown 声明的 SYS_PKG_VER；
        `token` 表示系统标识（如 ubuntu_22）。
    返回：返回 ``(标签, 说明)``；无可用镜像时标签为空串。
    """
    if declared:
        reference = _ref(target, f'{SYS_PKG_REPO}:{declared}_{token}')
        ok, _ = _crane(['digest', '--insecure', reference])
        if ok:
            return f'{declared}_{token}', ''
    ok, output = _crane(['ls', '--insecure', _ref(target, SYS_PKG_REPO)])
    if not ok:
        return '', f'无法列出 {SYS_PKG_REPO} 标签：{output[-120:]}'
    candidates = [line.strip() for line in output.splitlines() if line.strip().endswith('_' + token)]
    if not candidates:
        return '', f'仓库里没有 {token} 的系统包镜像'

    def version_key(tag):
        """把 ``1.1.1_ubuntu_22`` 转成可比较的整数元组。"""
        head = tag.split('_')[0]
        return tuple(int(part) for part in head.split('.') if part.isdigit())

    best = sorted(candidates, key=version_key)[-1]
    note = (f'声明版本 {declared}_{token} 不存在，已回退到 {best}' if declared
            else f'未声明 SYS_PKG_VER，使用 {best}')
    return best, note


def sync_packages(release, target, systems=None):
    """用 ``crane export`` 从 sys-pkg 镜像里抽出各操作系统的系统包。"""
    variables = read_ezdown_variables(source_archive(release))
    sys_pkg_ver = variables.get('SYS_PKG_VER', '')
    tokens = systems or (_manifest(release).get('selected_systems') or [])
    report = {'synced': [], 'skipped': [], 'missing': [], 'images': []}
    target_dir = packages_dir(release)
    _crane_login(target)
    for token in tokens:
        destination = target_dir / f'{token}.tgz'
        if destination.is_file() and destination.stat().st_size > 0:
            report['skipped'].append(token)
            continue
        tag, fallback_note = _pick_sys_pkg_tag(target, sys_pkg_ver, token)
        if not tag:
            report['missing'].append({'system': token, 'image': f'{SYS_PKG_REPO}:{sys_pkg_ver}_{token}',
                                      'reason': fallback_note or 'sys-pkg 镜像不存在'})
            continue
        reference = _ref(target, f'{SYS_PKG_REPO}:{tag}')
        if fallback_note:
            report.setdefault('warnings', []).append(f'{token}: {fallback_note}')
        written = False
        with tempfile.TemporaryDirectory(prefix='syspkg-') as tmp:
            # 先导出成文件再解包：管道流式解析对超时/中断很敏感，落盘后重试更容易定位。
            export_path = Path(tmp) / 'image.tar'
            ok, output = _crane(['export', '--insecure', reference, str(export_path)], timeout=900)
            if not ok:
                report['missing'].append({'system': token, 'image': reference, 'reason': output[-160:]})
                continue
            with tarfile.open(export_path, 'r:*') as tar:
                for member in tar:
                    parts = member.name.split('/')
                    # 成员形如 `packages/<token>.tgz`（也可能带 `./` 前缀），按文件名匹配。
                    if not member.isfile() or parts[-1] != f'{token}.tgz':
                        continue
                    if 'packages' not in parts[:-1]:
                        continue
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        continue
                    destination.write_bytes(extracted.read())
                    written = True
                    break
        if written:
            report['synced'].append(token)
            report['images'].append(reference)
        else:
            report['missing'].append({'system': token, 'image': reference, 'reason': '镜像里没有对应包'})
    return report


def sync_carriers(release, target):
    """把载体镜像推到私有仓库（kubeasz-k8s-bin / kubeasz-ext-bin）。"""
    variables = read_ezdown_variables(source_archive(release))
    _crane_login(target)
    specs = (
        (CARRIER_REPOS['k8s'], variables.get('K8S_BIN_VER', '')),
        (CARRIER_REPOS['ext'], variables.get('EXT_BIN_VER', '')),
    )
    report = {'synced': [], 'skipped': [], 'missing': []}
    for repo, tag in specs:
        if not tag:
            report['missing'].append({'repo': repo, 'reason': 'ezdown 未声明版本'})
            continue
        reference = _ref(target, f'{repo}:{tag}')
        ok, _ = _crane(['digest', '--insecure', reference])
        if ok:
            report['skipped'].append(reference)
            continue
        ok, output = _crane(['copy', '--insecure', f'{repo}:{tag}', reference])
        if ok:
            report['synced'].append(reference)
        else:
            report['missing'].append({'repo': repo, 'tag': tag, 'reason': output[-200:]})
    return report


def sync_images(release, target):
    """把清单里的镜像从上游仓库复制到私有仓库（已存在则跳过）。"""
    manifest = _manifest(release)
    _crane_login(target)
    images = []
    images.extend(manifest.get('default_images') or [])
    for group in (manifest.get('extra_images') or {}).values():
        images.extend(group or [])
    report = {'synced': [], 'skipped': [], 'missing': [], 'total': len(images)}
    prefix = target.pull_prefix
    for image in images:
        destination = _ref(target, image)
        ok, _ = _crane(['digest', '--insecure', destination])
        if ok:
            report['skipped'].append(image)
            continue
        source = f'docker.io/{image}'
        if image.startswith(prefix + '/'):
            source = image
        ok, output = _crane(['copy', '--insecure', source, destination])
        if ok:
            report['synced'].append(image)
        else:
            report['missing'].append({'image': image, 'reason': output[-160:]})
    return report


def sync(release, target=None, systems=None, images=True, packages=True, carriers=True):
    """补齐某个版本的离线介质，并回写清单里的源码 sha256 与系统清单。"""
    target = target or private_registry.codecare_target()
    report = {'release': artifacts.clean_version(release), 'registry': target.pull_prefix,
              'source': None, 'packages': None, 'carriers': None, 'images': None}
    report['source'] = sync_source(release)
    if packages:
        report['packages'] = sync_packages(release, target, systems=systems)
    if carriers:
        report['carriers'] = sync_carriers(release, target)
    if images:
        report['images'] = sync_images(release, target)
    manifest = _manifest(release)
    if manifest:
        source = source_archive(release)
        if source and Path(source).is_file():
            manifest.setdefault('source', {})
            manifest['source']['sha256'] = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        if systems:
            manifest['selected_systems'] = list(systems)
        elif report['packages'] and report['packages']['synced']:
            manifest['selected_systems'] = sorted(
                set(manifest.get('selected_systems') or []) | set(report['packages']['synced'])
            )
        _write_manifest(release, manifest)
    return report


def verify(release, target=None, systems=None, check_images=True):
    """只读校验某个版本的离线介质是否齐全、可用。

    参数：`release` 表示 kubeasz 版本；`target` 表示仓库目标；`systems` 表示要校验的系统 token
        （默认取清单里声明的）；`check_images` 表示是否逐个核对镜像是否存在于私有仓库。
    返回：返回汇总字典：``ok``、``source``、``packages``、``carriers``、``images``、
        ``versions``、``errors``、``warnings``。
    副作用：只读；会发起 registry 查询与读压缩包。
    """
    target = target or private_registry.codecare_target()
    version = artifacts.clean_version(release)
    report = {'release': version, 'registry': target.pull_prefix, 'ok': True,
              'source': {}, 'packages': [], 'carriers': [], 'images': {},
              'versions': {}, 'errors': [], 'warnings': []}
    if not _manifest(release):
        # 没有清单就没有镜像列表与系统清单，部署时无从判断「缺什么」，必须判失败。
        report['ok'] = False
        report['errors'].append('缺少 manifest.json（该版本的镜像/系统清单未生成，部署前需先同步制品）')

    # 1) 源码包
    archive = source_archive(release)
    source = {'path': str(archive) if archive else '', 'exists': bool(archive and Path(archive).is_file())}
    if not source['exists']:
        report['ok'] = False
        report['errors'].append('缺少源码包（releases/<ver>/source/kubeasz-<ver>.tar.gz）')
    else:
        try:
            variables = read_ezdown_variables(archive)
            source['variables'] = {
                key: variables.get(key) for key in
                ('K8S_BIN_VER', 'EXT_BIN_VER', 'SYS_PKG_VER', 'calicoVer', 'ciliumVer',
                 'flannelVer', 'corednsVer', 'pauseVer', 'metricsVer', 'kubeOvnVer', 'kubeRouterVer')
                if variables.get(key)
            }
            report['versions'] = dict(source['variables'])
            # 包内关键结构：ezctl / roles / playbooks
            with tarfile.open(archive, 'r:*') as tar:
                names = tar.getnames()
            for needed in ('ezctl', 'ezdown'):
                if not any(name.endswith('/' + needed) or name == needed for name in names):
                    report['ok'] = False
                    report['errors'].append(f'源码包里缺少 {needed}')
            if any(name.startswith('.git/') or '/.git/' in name for name in names):
                report['warnings'].append('源码包里含 .git 目录（体积偏大）')
            # ezctl 必须是 LF，否则部署时 bash 直接报 $'\r'
            with tarfile.open(archive, 'r:*') as tar:
                member = next(m for m in tar.getmembers() if m.name.endswith('/ezctl') or m.name == 'ezctl')
                payload = tar.extractfile(member).read()
            if b'\r\n' in payload:
                report['ok'] = False
                report['errors'].append('ezctl 是 CRLF 换行，请在 Linux 上重新打包')
            manifest = _manifest(release)
            recorded = str((manifest.get('source') or {}).get('sha256') or '')
            if recorded and recorded != hashlib.sha256(Path(archive).read_bytes()).hexdigest():
                report['ok'] = False
                report['errors'].append('源码包 sha256 与清单不一致（包被替换过，需更新清单）')
            for key, expected in (('kubernetes_version', variables.get('K8S_BIN_VER', '').lstrip('v')),
                                  ('kubeasz_version', version)):
                actual = str(manifest.get(key) or '')
                if actual and expected and actual != expected:
                    report['warnings'].append(f'清单 {key}={actual} 与源码包声明 {expected} 不一致')
        except MediaError as exc:
            report['ok'] = False
            report['errors'].append(exc.message)
        except Exception as exc:  # noqa: BLE001 - 校验要尽量给出结论而不是抛栈
            report['ok'] = False
            report['errors'].append(f'读取源码包失败：{exc}')
    report['source'] = source

    # 2) 系统包
    manifest = _manifest(release)
    tokens = systems or (manifest.get('selected_systems') or [])
    sys_pkg_ver = (source.get('variables') or {}).get('SYS_PKG_VER', '')
    pkg_dir = None
    try:
        pkg_dir = media_root(release) / 'packages' if media_root(release) else None
    except MediaError:
        pkg_dir = None
    for token in tokens:
        item = {'system': token}
        candidate = (pkg_dir / f'{token}.tgz') if pkg_dir else None
        if candidate is not None and candidate.is_file() and candidate.stat().st_size > 0:
            item.update({'status': 'ready', 'size': candidate.stat().st_size})
        elif sys_pkg_ver:
            reference = _ref(target, f'{SYS_PKG_REPO}:{sys_pkg_ver}_{token}')
            ok, _ = _crane(['digest', '--insecure', reference])
            item.update({'status': 'in-registry' if ok else 'missing', 'image': reference})
            if not check_images:
                item['status'] = 'unknown'
        else:
            item['status'] = 'missing'
        if item['status'] == 'missing':
            report['ok'] = False
            report['errors'].append(f'缺少系统包 {token}.tgz（sys-pkg 镜像也不可达）')
        report['packages'].append(item)

    # 3) 载体镜像
    for repo, tag in ((CARRIER_REPOS['k8s'], (source.get('variables') or {}).get('K8S_BIN_VER', '')),
                      (CARRIER_REPOS['ext'], (source.get('variables') or {}).get('EXT_BIN_VER', ''))):
        item = {'repo': repo, 'tag': tag}
        if not tag:
            item['status'] = 'missing'
            report['ok'] = False
            report['errors'].append(f'{repo} 的版本未在 ezdown 里声明')
        else:
            reference = _ref(target, f'{repo}:{tag}')
            ok, _ = _crane(['digest', '--insecure', reference]) if check_images else (False, '')
            item.update({'status': 'ready' if ok else 'missing', 'image': reference})
            if not ok and check_images:
                report['ok'] = False
                report['errors'].append(f'私有仓库里没有载体镜像 {reference}')
        report['carriers'].append(item)

    # 4) 镜像
    images = list(manifest.get('default_images') or [])
    extra = manifest.get('extra_images') or {}
    for group, names in extra.items():
        for name in names or []:
            images.append(name)
    images = list(dict.fromkeys(images))
    missing = []
    if check_images:
        for image in images:
            ok, _ = _crane(['digest', '--insecure', _ref(target, image)])
            if not ok:
                missing.append(image)
    report['images'] = {'total': len(images), 'missing': missing,
                        'checked': bool(check_images), 'groups': sorted(extra.keys())}
    if missing:
        report['ok'] = False
        report['errors'].append(f'私有仓库缺少 {len(missing)} 个镜像：' + '、'.join(missing[:8]))
    if not images:
        report['warnings'].append('清单里没有镜像列表（manifest.default_images 为空）')

    # 5) 版本口径：清单里的镜像 tag 必须与源码包 ezdown 的声明一致。
    # 只比较「清单里有这个仓库」的组件：没列出来的组件说明本版本不用它。
    repo_variables = {
        'calicoVer': ('calico/cni', 'calico/node', 'calico/kube-controllers'),
        'corednsVer': ('coredns/coredns',),
        'pauseVer': ('easzlab/pause',),
        'metricsVer': ('easzlab/metrics-server',),
        'dnsNodeCacheVer': ('easzlab/k8s-dns-node-cache',),
        'flannelVer': ('flannel/flannel',),
        'kubeOvnVer': ('kubeovn/kube-ovn',),
        'kubeRouterVer': ('cloudnativelabs/kube-router',),
        # hubble-ui / hubble-ui-backend 有独立的版本号（如 v0.13.2），不随 ciliumVer 走，不能比。
        'ciliumVer': ('cilium/cilium', 'cilium/operator-generic', 'cilium/hubble-relay'),
    }
    declared_variables = source.get('variables') or {}
    for variable, repos in repo_variables.items():
        declared = str(declared_variables.get(variable) or '').strip()
        if not declared:
            continue
        for repo in repos:
            tags = [image.split(':', 1)[1] for image in images
                    if ':' in image and image.split(':', 1)[0] == repo]
            if not tags:
                continue
            if all(tag.lstrip('v') != declared.lstrip('v') for tag in tags):
                report['warnings'].append(
                    f'{repo} 清单 tag 为 {tags[0]}，而 ezdown 声明 {declared}；'
                    '部署该组件前请同步对应镜像并更新清单'
                )
    return report
