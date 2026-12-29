"""kubeasz 离线介质的同步与校验。

用法示例::

    python manage.py kubeasz_media verify --release 3.7.1
    python manage.py kubeasz_media verify --release 3.7.1 --json --skip-images
    python manage.py kubeasz_media sync   --release 3.6.7 --systems ubuntu_22,rocky_8
    python manage.py kubeasz_media plan   --release 3.6.7

介质口径与 kubeasz 的 ``ezdown`` 一致：源码包、系统包（sys-pkg 镜像）、
镜像（默认 + 可选插件）、载体镜像（kubeasz-k8s-bin / ext-bin）。
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from k8s_deployment.services import kubeasz_media, private_registry


class Command(BaseCommand):
    """同步或校验某个 kubeasz 版本的离线介质。"""

    help = '同步/校验 kubeasz 版本的离线介质（源码、系统包、镜像、载体）'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=('verify', 'sync', 'plan'),
                            help='verify=只读校验；sync=补齐缺失介质；plan=只打印计划')
        parser.add_argument('--release', required=True, help='kubeasz 版本号，例如 3.7.1')
        parser.add_argument('--systems', default='', help='逗号分隔的系统 token，默认取清单声明')
        parser.add_argument('--json', action='store_true', help='以 JSON 输出结果')
        parser.add_argument('--skip-images', action='store_true', help='跳过镜像逐个核对（更快）')
        parser.add_argument('--skip-packages', action='store_true', help='sync 时不处理系统包')
        parser.add_argument('--skip-carriers', action='store_true', help='sync 时不处理载体镜像')
        parser.add_argument('--skip-sync-images', action='store_true', help='sync 时不复制镜像')
        parser.add_argument('--floor', action='store_true',
                            help='校验失败时以退出码 1 结束（便于流水线/定时任务判断）')

    def handle(self, *args, **options):
        """执行 verify / sync / plan。"""
        release = options['release']
        systems = [item.strip() for item in (options.get('systems') or '').split(',') if item.strip()]
        target = private_registry.codecare_target()
        action = options['action']

        if action == 'plan':
            payload = self._plan(release, systems)
        elif action == 'verify':
            payload = kubeasz_media.verify(
                release, target=target, systems=systems or None,
                check_images=not options['skip_images'],
            )
        else:
            payload = kubeasz_media.sync(
                release, target=target, systems=systems or None,
                images=not options['skip_sync_images'],
                packages=not options['skip_packages'],
                carriers=not options['skip_carriers'],
            )

        if options['json']:
            self.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            self._print(action, payload)

        if action == 'verify' and not payload.get('ok') and options['floor']:
            raise CommandError('介质校验未通过')

    def _plan(self, release, systems):
        """打印该版本按 ezdown 口径需要哪些介质（不下载）。"""
        archive = kubeasz_media.source_archive(release)
        payload = {'release': release, 'source': str(archive) if archive else '',
                   'has_source': bool(archive and archive.is_file()), 'required': {}}
        if payload['has_source']:
            variables = kubeasz_media.read_ezdown_variables(archive)
            payload['required'] = {
                'source': str(archive),
                'k8s_bin': f"easzlab/kubeasz-k8s-bin:{variables.get('K8S_BIN_VER', '?')}",
                'ext_bin': f"easzlab/kubeasz-ext-bin:{variables.get('EXT_BIN_VER', '?')}",
                'sys_pkg': f"easzlab/kubeasz-sys-pkg:{variables.get('SYS_PKG_VER', '?')}_<os>",
                'systems': systems or (kubeasz_media._manifest(release).get('selected_systems') or []),
            }
        return payload

    def _print(self, action, payload):
        """人类可读输出。"""
        if action == 'plan':
            self.stdout.write(f"版本 {payload['release']} 计划：")
            if not payload['has_source']:
                self.stdout.write(self.style.WARNING('  源码包不存在，sync 会先下载'))
                return
            for key, value in (payload.get('required') or {}).items():
                self.stdout.write(f'  {key}: {value}')
            return

        if action == 'verify':
            ok = payload.get('ok')
            self.stdout.write(f"版本 {payload['release']} 校验：{self.style.SUCCESS('通过') if ok else self.style.ERROR('未通过')}")
            source = payload.get('source') or {}
            self.stdout.write(f"  源码: {'存在' if source.get('exists') else '缺失'} {source.get('path', '')}")
            for item in payload.get('packages') or []:
                self.stdout.write(f"  系统包 {item['system']}: {item['status']}")
            for item in payload.get('carriers') or []:
                self.stdout.write(f"  载体 {item['repo']}: {item['status']}")
            images = payload.get('images') or {}
            self.stdout.write(f"  镜像: 共 {images.get('total')} 个，缺失 {len(images.get('missing') or [])} 个"
                              f"（{'已核对' if images.get('checked') else '未核对'}）")
            for missing in (images.get('missing') or [])[:10]:
                self.stdout.write(f"    - {missing}")
            for warning in payload.get('warnings') or []:
                self.stdout.write(self.style.WARNING(f'  警告: {warning}'))
            for error in payload.get('errors') or []:
                self.stdout.write(self.style.ERROR(f'  错误: {error}'))
            return

        self.stdout.write(f"版本 {payload['release']} 同步完成（仓库 {payload.get('registry')}）")
        for key in ('source', 'packages', 'carriers', 'images'):
            section = payload.get(key)
            if not section:
                continue
            if key == 'source':
                self.stdout.write(f"  源码: {section.get('action')}")
                continue
            synced = section.get('synced') or []
            missing = section.get('missing') or []
            self.stdout.write(f"  {key}: 新增 {len(synced)}，缺失 {len(missing)}")
            for item in missing[:10]:
                self.stdout.write(self.style.WARNING(f'    - {item}'))
