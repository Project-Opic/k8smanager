from django.db.models import Q
from rest_framework import viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from ops.permissions import AdminOnlyPermission, user_organization
from ops.services.client_ip import request_client_ip
from platform_logs.models import AuditLog

from .models import K8sVersionMapping, SupportedOperatingSystem
from .serializers import K8sVersionMappingSerializer, SupportedOperatingSystemSerializer


class K8sConfigPagination(PageNumberPagination):
    """配置中心列表分页：每页 10 条。"""

    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


class ConfigCatalogViewSet(viewsets.ModelViewSet):
    """配置中心目录的通用增删改查，统一处理关键字过滤和审计日志。"""

    pagination_class = K8sConfigPagination
    permission_code = 'page.k8s.config.view'
    search_fields = ()
    # 审计日志中展示的资源名称，由具体子类覆盖。
    audit_resource = '配置中心'

    def get_queryset(self):
        """按关键字过滤配置项并按排序字段返回。

        参数：无。
        返回：返回过滤后的配置项查询集。
        副作用：只读取数据库，不修改持久化数据。
        """
        queryset = super().get_queryset()
        keyword = self.request.query_params.get('q', '').strip()
        if keyword and self.search_fields:
            query = Q()
            for field in self.search_fields:
                query |= Q(**{f'{field}__icontains': keyword})
            queryset = queryset.filter(query)
        return queryset

    def write_audit(self, action, instance):
        """写入配置中心业务审计日志。

        参数：`action` 表示业务动作；`instance` 表示受影响的配置项。
        返回：无显式返回值。
        副作用：向审计日志表写入一条记录。
        """
        AuditLog.objects.create(
            organization=user_organization(self.request.user),
            actor=getattr(self.request.user, 'username', 'system') or 'system',
            action=f'K8sConfig.{action}',
            resource=self.audit_resource,
            ip_address=request_client_ip(self.request),
            detail={'id': instance.pk, 'name': str(instance)},
        )

    def perform_create(self, serializer):
        """保存新增配置项并写入审计记录。

        参数：`serializer` 表示通过校验的序列化器。
        返回：无显式返回值。
        副作用：向配置表写入数据并记录审计日志。
        """
        instance = serializer.save()
        self.write_audit('create', instance)

    def perform_update(self, serializer):
        """保存配置项变更并写入审计记录。

        参数：`serializer` 表示通过校验的序列化器。
        返回：无显式返回值。
        副作用：修改配置表数据并记录审计日志。
        """
        instance = serializer.save()
        self.write_audit('update', instance)

    def perform_destroy(self, instance):
        """删除配置项并写入审计记录。

        参数：`instance` 表示待删除的配置项。
        返回：无显式返回值。
        副作用：删除配置表数据并记录审计日志。
        """
        self.write_audit('delete', instance)
        instance.delete()


class K8sVersionMappingViewSet(ConfigCatalogViewSet):
    """Kubernetes 版本对应关系配置的增删改查。"""

    queryset = K8sVersionMapping.objects.prefetch_related('supported_systems').all()
    serializer_class = K8sVersionMappingSerializer
    search_fields = ('kubernetes_version', 'kubeasz_version', 'remark')
    audit_resource = '版本对应关系'


class SupportedOperatingSystemViewSet(ConfigCatalogViewSet):
    """支持的操作系统配置的增删改查。"""

    queryset = SupportedOperatingSystem.objects.all()
    serializer_class = SupportedOperatingSystemSerializer
    search_fields = ('os_type', 'version', 'name', 'remark')
    audit_resource = '支持的操作系统'


class K8sDeployOptionView(APIView):
    """返回集群部署向导可用的版本和操作系统选项。

    该接口只回读配置中心中已启用的配置，因此按部署页面权限校验，
    使部署人员无需拥有配置中心的编辑权限即可填写部署向导。
    """

    permission_code = 'page.k8s.deploy.view'

    def get(self, request):
        """返回按排序输出的版本对应关系和操作系统清单。

        参数：`request` 表示当前查询请求。
        返回：返回版本与操作系统两组选项数据。
        副作用：只读取数据库，不修改持久化数据。
        """
        versions = K8sVersionMapping.objects.filter(is_active=True).prefetch_related('supported_systems')
        systems = SupportedOperatingSystem.objects.filter(is_active=True)
        return Response({
            'versions': [
                {
                    'id': item.id,
                    'kubernetes_version': item.kubernetes_version,
                    'kubeasz_version': item.kubeasz_version,
                    'supported_system_ids': list(
                        item.supported_systems.filter(is_active=True).values_list('id', flat=True)
                    ),
                }
                for item in versions
            ],
            'systems': [
                {
                    'id': item.id,
                    'name': item.name,
                    'os_type': item.os_type,
                    'version': item.version,
                    'notes_url': item.notes_url,
                }
                for item in systems
            ],
        })

class K8sRegistryConfigView(APIView):
    """平台设置 → 私有镜像仓库：读取生效配置、保存、连通性测试与立即改写。

    配置存 ``SystemSetting(key='k8s.registry')``，由
    ``k8s_deployment.services.private_registry.codecare_target()`` 优先读取（高于环境变量），
    保存后下一次部署即生效；``rewrite`` 用于把已解压的 kubeasz 源码立即改写到新前缀。
    """

    permission_classes = [AdminOnlyPermission]

    def _payload(self):
        """返回当前生效的仓库配置（不回显口令）。"""
        from django.conf import settings as dj_settings

        from k8s_deployment.services import private_registry

        data = private_registry.codecare_target().describe()
        data['preloaded'] = bool(getattr(dj_settings, 'K8S_DEPLOY_REGISTRY_PRELOADED', False))
        data['artifact_local_dir'] = getattr(dj_settings, 'K8S_DEPLOY_ARTIFACT_LOCAL_DIR', '')
        data['from_db'] = bool(private_registry.db_config())
        return data

    def get(self, request):
        """读取当前配置。"""
        return Response(self._payload())

    def put(self, request):
        """保存配置；口令收到掩码时保留原值。"""
        from k8s_deployment.services import private_registry

        payload = request.data.get('value') if isinstance(request.data, dict) else None
        merged = private_registry.save_db_config(payload or request.data or {})
        return Response({'saved': True, 'value': {k: ('********' if k == 'password' and v else v)
                                                  for k, v in merged.items()}, **self._payload()})

    def post(self, request):
        """执行连通性测试（action=test）或立即改写 kubeasz 源码（action=rewrite）。"""
        from django.conf import settings as dj_settings

        from k8s_deployment.services import private_registry

        action = str(request.data.get('action') or 'test')
        target = private_registry.codecare_target()
        if action == 'verify':
            # 只读校验：确认当前环境里全部 kubeasz（已解压树 + 制品源各版本源码包）都已改写到位。
            try:
                return Response(private_registry.verify_all(target))
            except private_registry.PrivateRegistryError as exc:
                return Response({'ok': False, 'error': exc.message}, status=400)
        if action == 'rewrite':
            # 全量改写：当前已解压的源码树 + 本地制品源里每个版本的源码包，并逐项校验残留。
            # 这样配置一次仓库，包括后续新增补的 kubeasz 版本在内都会指向新地址。
            try:
                report = private_registry.rewrite_all(target, force=bool(request.data.get('force', True)))
            except private_registry.PrivateRegistryError as exc:
                return Response({'ok': False, 'error': exc.message}, status=400)
            return Response(report)
        probed = private_registry.probe(target)
        auth = ''
        if probed['reachable'] and target.username:
            try:
                auth = private_registry.registry_login(target)
            except private_registry.PrivateRegistryError as exc:
                return Response({**probed, 'auth': False, 'auth_message': exc.message})
        return Response({**probed, 'auth': bool(auth), 'auth_message': f'已通过 {auth} 登录' if auth else '未配置账号'})


class K8sMediaView(APIView):
    """离线介质：按 kubeasz 的 ezdown 口径校验/补齐某个版本的源码、系统包、镜像与载体。

    ``GET ?release=3.7.1`` 返回校验结果（默认逐个核对镜像）；
    ``POST {action: verify|sync, release, systems, skip_images}`` 执行校验或补齐。
    """

    permission_code = 'page.platform.settings'

    def get_permissions(self):
        """介质操作只在平台设置页可用，统一按管理员校验。"""
        return [AdminOnlyPermission()]

    def get(self, request):
        """校验指定版本（``release`` 缺省取配置中心启用的最高版本）。"""
        release = str(request.query_params.get('release') or '').strip() or self._default_release()
        if not release:
            return Response({'ok': False, 'error': '未指定 kubeasz 版本'}, status=400)
        skip_images = str(request.query_params.get('skip_images') or '').lower() in ('1', 'true', 'yes')
        return Response(self._run('verify', release, request.query_params.get('systems') or '',
                                  skip_images=skip_images))

    def post(self, request):
        """执行 ``verify`` 或 ``sync``。"""
        action = str(request.data.get('action') or 'verify').strip().lower()
        release = str(request.data.get('release') or '').strip() or self._default_release()
        if action not in ('verify', 'sync'):
            return Response({'ok': False, 'error': 'action 只能是 verify 或 sync'}, status=400)
        if not release:
            return Response({'ok': False, 'error': '未指定 kubeasz 版本'}, status=400)
        return Response(self._run(action, release, request.data.get('systems') or '',
                                  skip_images=bool(request.data.get('skip_images'))))

    @staticmethod
    def _default_release():
        """取配置中心里启用的最高 kubeasz 版本作为默认值。"""
        from .models import K8sVersionMapping

        versions = [item.kubeasz_version for item in K8sVersionMapping.objects.filter(is_active=True)]
        if not versions:
            return ''

        def _key(value):
            """把版本号转成可比较的整数元组。"""
            return tuple(int(chunk) if chunk.isdigit() else 0
                         for chunk in str(value).replace('-', '.').split('.'))

        return sorted(versions, key=_key)[-1]

    @staticmethod
    def _run(action, release, systems, skip_images=False):
        """执行介质操作并把异常转成可读错误。"""
        from k8s_deployment.services import kubeasz_media, private_registry

        tokens = [item.strip() for item in str(systems or '').split(',') if item.strip()]
        target = private_registry.codecare_target()
        try:
            if action == 'sync':
                return kubeasz_media.sync(release, target=target, systems=tokens or None)
            return kubeasz_media.verify(
                release, target=target, systems=tokens or None, check_images=not skip_images,
            )
        except kubeasz_media.MediaError as exc:
            return {'ok': False, 'error': exc.message, 'code': exc.code}
