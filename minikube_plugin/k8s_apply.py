"""Small kubernetes_asyncio create-or-patch helpers for bootstrap()'s synchronous context.

`ClusterProvider`/`StorageProtocolHandler`/`RegistryProtocolHandler.bootstrap()` are synchronous
methods (mirroring every other core/plugin bootstrap() — e.g. `GkeClusterProvider.bootstrap` uses
a synchronous `google-auth` session), so the K8s object application these bootstrap() hooks need
runs a small async body via `run_k8s()`/`asyncio.run()` rather than becoming async itself. Mirrors
`backend/services/app_deployment.py`'s `_create_or_patch_namespaced` pattern and reuses its
request-timeout constant.
"""
import asyncio

from kubernetes_asyncio import config as k8s_config, client
from kubernetes_asyncio.client.exceptions import ApiException

from backend.services.k8s_client import API_REQUEST_TIMEOUT_SECONDS

# A cluster-installed admission webhook (e.g. Kueue's, which mutates every Deployment
# create/update cluster-wide with failurePolicy: Fail) can be unreachable for a while — its pod
# sandbox got recreated (e.g. by a Minikube restart), it's still starting, etc. — causing the
# apiserver to reject an otherwise-valid request with a 500. That's transient, not a real
# conflict, so retry before giving up rather than crashing bootstrap() over webhook downtime.
# 180s/3s mirrors backend/services/cluster_job_provisioning.py's KUEUE_CONTROLLER_POLL_TIMEOUT/
# INTERVAL_SECONDS (that module's own kueue-controller-readiness wait) rather than a fresh guess —
# a live cluster's Kueue pod has been observed taking minutes, not seconds, to become reachable
# again after a Minikube restart (readiness probe still 404ing 10 minutes in).
WEBHOOK_RETRY_TIMEOUT_SECONDS = 180
WEBHOOK_RETRY_DELAY_SECONDS = 3


async def _call_with_webhook_retry(call):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WEBHOOK_RETRY_TIMEOUT_SECONDS
    while True:
        try:
            return await call()
        except ApiException as e:
            if e.status < 500 or loop.time() >= deadline:
                raise
            await asyncio.sleep(WEBHOOK_RETRY_DELAY_SECONDS)


async def _create_or_patch(create, patch, extra_conflict_statuses=()) -> None:
    try:
        await _call_with_webhook_retry(create)
    except ApiException as e:
        if e.status != 409 and e.status not in extra_conflict_statuses:
            raise
        await _call_with_webhook_retry(patch)


def run_k8s(coro_fn):
    """Run an async body against the local kubeconfig — the host's Minikube, reachable because
    the bootstrap container mounts `~/.kube` from the host and runs with `--network host` (see
    minikube_vm.py's module docstring) — and return its result."""
    async def _wrapper():
        await k8s_config.load_kube_config()
        api_client = client.ApiClient()
        try:
            return await coro_fn(api_client)
        finally:
            await api_client.close()
    return asyncio.run(_wrapper())


async def ensure_namespace(api_client, name: str) -> None:
    core_api = client.CoreV1Api(api_client)
    namespace = client.V1Namespace(metadata=client.V1ObjectMeta(name=name))
    await _create_or_patch(
        create=lambda: core_api.create_namespace(namespace, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: core_api.patch_namespace(name, namespace, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
    )


async def apply_secret(api_client, namespace: str, name: str, *, string_data=None, data=None, secret_type=None) -> None:
    core_api = client.CoreV1Api(api_client)
    secret = client.V1Secret(
        api_version="v1", kind="Secret",
        metadata=client.V1ObjectMeta(name=name, namespace=namespace),
        type=secret_type, string_data=string_data, data=data,
    )
    await _create_or_patch(
        create=lambda: core_api.create_namespaced_secret(
            namespace, secret, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: core_api.patch_namespaced_secret(
            name, namespace, secret, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
    )


async def apply_config_map(api_client, namespace: str, name: str, data: dict) -> None:
    core_api = client.CoreV1Api(api_client)
    config_map = client.V1ConfigMap(
        api_version="v1", kind="ConfigMap",
        metadata=client.V1ObjectMeta(name=name, namespace=namespace),
        data=data,
    )
    await _create_or_patch(
        create=lambda: core_api.create_namespaced_config_map(
            namespace, config_map, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: core_api.patch_namespaced_config_map(
            name, namespace, config_map, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
    )


async def apply_deployment(api_client, namespace: str, deployment) -> None:
    apps_api = client.AppsV1Api(api_client)
    name = deployment.metadata.name
    await _create_or_patch(
        create=lambda: apps_api.create_namespaced_deployment(
            namespace, deployment, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: apps_api.patch_namespaced_deployment(
            name, namespace, deployment, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
    )


async def apply_service(api_client, namespace: str, service) -> None:
    """A NodePort Service that already exists (e.g. the registry's, re-bootstrapped) re-creates
    as a 422 "provided port is already allocated" rather than the usual 409 "already exists" —
    the apiserver's port allocator validates nodePort availability before the name-uniqueness
    check ever runs, so it rejects a create attempt that collides with the Service's own
    already-assigned port. Treat 422 as a conflict too, so this still falls back to patch()
    instead of failing every idempotent re-run once the Service exists."""
    core_api = client.CoreV1Api(api_client)
    name = service.metadata.name
    await _create_or_patch(
        create=lambda: core_api.create_namespaced_service(
            namespace, service, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: core_api.patch_namespaced_service(
            name, namespace, service, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        extra_conflict_statuses=(422,),
    )


async def apply_persistent_volume(api_client, pv) -> None:
    """`pv` may be a `client.V1PersistentVolume` model instance (storage_protocol.py's MinIO PV)
    or a plain dict from `yaml.safe_load()` (cluster_provider.py's Postgres PV) — the
    kubernetes_asyncio client serializes either just fine, but `.metadata.name` only works on the
    model instance."""
    core_api = client.CoreV1Api(api_client)
    name = pv["metadata"]["name"] if isinstance(pv, dict) else pv.metadata.name
    await _create_or_patch(
        create=lambda: core_api.create_persistent_volume(
            pv, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: core_api.patch_persistent_volume(
            name, pv, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
    )


async def apply_persistent_volume_claim(api_client, namespace: str, pvc) -> None:
    core_api = client.CoreV1Api(api_client)
    name = pvc.metadata.name
    await _create_or_patch(
        create=lambda: core_api.create_namespaced_persistent_volume_claim(
            namespace, pvc, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
        patch=lambda: core_api.patch_namespaced_persistent_volume_claim(
            name, namespace, pvc, _request_timeout=API_REQUEST_TIMEOUT_SECONDS),
    )


async def delete_namespace(api_client, name: str) -> None:
    """Delete a namespace, tolerating "already gone" (HTTP 404). Deleting a namespace cascades to
    every object in it (Deployment/Service/Secret/ConfigMap/PVC), so a bootstrap()'s teardown()
    counterpart only needs this plus any cluster-scoped objects (e.g. a PersistentVolume) it
    created outside the namespace. Idempotent, matching bootstrap()'s idempotency."""
    core_api = client.CoreV1Api(api_client)
    try:
        await core_api.delete_namespace(name, _request_timeout=API_REQUEST_TIMEOUT_SECONDS)
    except ApiException as e:
        if e.status != 404:
            raise


async def delete_persistent_volume(api_client, name: str) -> None:
    """Delete a cluster-scoped PersistentVolume, tolerating "already gone" (HTTP 404). PVs are not
    namespaced, so deleting the owning namespace does not remove them."""
    core_api = client.CoreV1Api(api_client)
    try:
        await core_api.delete_persistent_volume(name, _request_timeout=API_REQUEST_TIMEOUT_SECONDS)
    except ApiException as e:
        if e.status != 404:
            raise


async def wait_deployment_available(api_client, namespace: str, name: str, timeout_seconds: int = 300) -> None:
    apps_api = client.AppsV1Api(api_client)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        deployment = await apps_api.read_namespaced_deployment(
            name, namespace, _request_timeout=API_REQUEST_TIMEOUT_SECONDS)
        for condition in (deployment.status.conditions or []):
            if condition.type == "Available" and condition.status == "True":
                return
        if loop.time() >= deadline:
            raise RuntimeError(f"Timed out waiting for Deployment {namespace}/{name} to become available")
        await asyncio.sleep(3)
