"""MinIO protocol handler.

`provision()`/`test_connection()` are genuinely per-backend-parametrized: they read
`backend.bucket_prefix`/`backend.config` (the MinIO endpoint and admin credentials for
*that specific endpoint*) instead of global `settings` — see docs/plans/storage-admin-ui.md
Design decisions. Every MinIO backend, including the original bootstrap row, goes through this
identical path; there is no "the default row still reads settings" carve-out.

`mint()` (short-lived, per-launch credentials via MinIO's expiring service accounts / native STS)
is genuinely new functionality, not an extraction of existing code — there is no such logic in
`minio_service.py` today. It is deliberately left unimplemented here. `credential_strategy`
defaults to `static-key` everywhere today, so this stub is never hit on the bootstrap backend.

`bootstrap()` is real provisioning (moved here, upgraded, from
docs/plans/minikube-provisioning-plugin.md): it ports the deleted `dev/setup-minio.sh`'s TLS cert
generation + Deployment/Service/PV/PVC apply into `kubernetes_asyncio` calls (matching
`app_deployment.py`'s style), after first making sure the host's local Minikube is up
(`minikube_vm.ensure_minikube_running` — idempotent, safe regardless of which axis's bootstrap()
happens to run first).
"""
import asyncio
import base64
import os
import subprocess

from kubernetes_asyncio import client

from backend.config import settings
from backend.services.storage_protocols import StorageProtocolHandler
from minikube_plugin.minio_service import setup_project_storage, get_minio_client_for_backend
from minikube_plugin.minikube_vm import (
    ensure_minikube_running, data_dir, host_public_ip, exposed_host_port,
)
from minikube_plugin.k8s_apply import (
    ensure_namespace, apply_secret, apply_deployment, apply_service,
    apply_persistent_volume, apply_persistent_volume_claim, wait_deployment_available, run_k8s,
    delete_namespace, delete_persistent_volume,
)

# Pinned exactly like dev/images.env (kept in manual sync with it — see that file's header
# comment about cold `minikube delete` starts needing a pinned, already-mirrored tag).
MINIO_IMAGE = "minio/minio:RELEASE.2025-09-07T16-13-09Z"

MINIO_NAMESPACE = "minio"
JOBS_NAMESPACE = "nagelfluh-jobs"

# Matches the console NodePort on the Service applied by _bootstrap_async() below.
CONSOLE_NODE_PORT = 30901


def _pod_endpoint(endpoint: str) -> str:
    """Translate a backend-facing MinIO endpoint (e.g. the dev host's `https://localhost:9000`,
    reached via a port-forward / NodePort) to the in-cluster address a job pod must use. In prod
    the ConfigMap already sets the in-cluster service name as the endpoint, so this is a no-op
    there. This is the dev-convenience that used to live inline in job_orchestrator; it lives here
    now so job_orchestrator never branches on protocol."""
    if not endpoint:
        return endpoint
    return endpoint.replace(
        "https://localhost:9000",
        "https://minio-nagelfluh.nagelfluh-jobs.svc.cluster.local:9000",
    ).replace(
        "http://localhost:9000",
        "http://minio-nagelfluh.nagelfluh-jobs.svc.cluster.local:9000",
    )


def _ensure_self_signed_cert(cert_dir: str) -> tuple[str, str]:
    """Reuses a persisted cert if one already exists under NAGELFLUH_DATA_DIR (survives
    `minikube delete`), otherwise mints a new one — same openssl invocation as the deleted
    dev/setup-minio.sh. Level A TLS (encrypt, skip server-identity verification), so SANs don't
    matter beyond being present."""
    cert_file = os.path.join(cert_dir, "public.crt")
    key_file = os.path.join(cert_dir, "private.key")
    if os.path.exists(cert_file) and os.path.exists(key_file):
        return cert_file, key_file

    os.makedirs(cert_dir, exist_ok=True)
    subprocess.run([
        "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
        "-keyout", key_file, "-out", cert_file,
        "-days", "3650", "-subj", "/CN=minio",
        "-addext", "subjectAltName=DNS:minio,DNS:minio.minio.svc.cluster.local,DNS:localhost,IP:127.0.0.1",
    ], check=True, capture_output=True)
    os.chmod(key_file, 0o600)
    return cert_file, key_file


async def _bootstrap_async(root_user: str, root_password: str) -> None:
    cert_dir = os.path.join(data_dir(), "certs", "minio")
    cert_file, key_file = _ensure_self_signed_cert(cert_dir)
    with open(cert_file, "rb") as f:
        cert_bytes = f.read()
    with open(key_file, "rb") as f:
        key_bytes = f.read()

    await ensure_namespace(MINIO_NAMESPACE)
    await ensure_namespace(JOBS_NAMESPACE)

    await apply_secret(
        MINIO_NAMESPACE, "minio-tls", secret_type="kubernetes.io/tls",
        data={
            "tls.crt": base64.b64encode(cert_bytes).decode(),
            "tls.key": base64.b64encode(key_bytes).decode(),
        },
    )

    await apply_persistent_volume(client.V1PersistentVolume(
        api_version="v1", kind="PersistentVolume",
        metadata=client.V1ObjectMeta(name="nagelfluh-minio"),
        spec=client.V1PersistentVolumeSpec(
            capacity={"storage": "10Gi"},
            access_modes=["ReadWriteOnce"],
            persistent_volume_reclaim_policy="Retain",
            storage_class_name="",
            host_path=client.V1HostPathVolumeSource(path="/mnt/nagelfluh-data/minio"),
        ),
    ))
    await apply_persistent_volume_claim(MINIO_NAMESPACE, client.V1PersistentVolumeClaim(
        api_version="v1", kind="PersistentVolumeClaim",
        metadata=client.V1ObjectMeta(name="minio-pvc", namespace=MINIO_NAMESPACE),
        spec=client.V1PersistentVolumeClaimSpec(
            access_modes=["ReadWriteOnce"],
            resources=client.V1VolumeResourceRequirements(requests={"storage": "10Gi"}),
            storage_class_name="",
            volume_name="nagelfluh-minio",
        ),
    ))

    deployment = client.V1Deployment(
        api_version="apps/v1", kind="Deployment",
        metadata=client.V1ObjectMeta(name="minio", namespace=MINIO_NAMESPACE),
        spec=client.V1DeploymentSpec(
            replicas=1,
            selector=client.V1LabelSelector(match_labels={"app": "minio"}),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels={"app": "minio"}),
                spec=client.V1PodSpec(containers=[client.V1Container(
                    name="minio",
                    image=MINIO_IMAGE,
                    image_pull_policy="IfNotPresent",
                    args=["server", "/data", "--console-address", ":9001"],
                    env=[
                        client.V1EnvVar(name="MINIO_ROOT_USER", value=root_user),
                        client.V1EnvVar(name="MINIO_ROOT_PASSWORD", value=root_password),
                    ],
                    ports=[
                        client.V1ContainerPort(container_port=9000, name="api"),
                        client.V1ContainerPort(container_port=9001, name="console"),
                    ],
                    volume_mounts=[
                        client.V1VolumeMount(name="data", mount_path="/data"),
                        client.V1VolumeMount(name="tls-certs", mount_path="/root/.minio/certs", read_only=True),
                    ],
                )], volumes=[
                    client.V1Volume(name="data", persistent_volume_claim=
                        client.V1PersistentVolumeClaimVolumeSource(claim_name="minio-pvc")),
                    client.V1Volume(name="tls-certs", secret=client.V1SecretVolumeSource(
                        secret_name="minio-tls",
                        items=[
                            client.V1KeyToPath(key="tls.crt", path="public.crt"),
                            client.V1KeyToPath(key="tls.key", path="private.key"),
                        ],
                    )),
                ]),
            ),
        ),
    )
    await apply_deployment(MINIO_NAMESPACE, deployment)

    await apply_service(MINIO_NAMESPACE, client.V1Service(
        api_version="v1", kind="Service",
        metadata=client.V1ObjectMeta(name="minio", namespace=MINIO_NAMESPACE),
        spec=client.V1ServiceSpec(
            type="NodePort",
            selector={"app": "minio"},
            ports=[
                client.V1ServicePort(port=9000, target_port=9000, node_port=30900, name="api"),
                client.V1ServicePort(port=9001, target_port=9001, node_port=CONSOLE_NODE_PORT, name="console"),
            ],
        ),
    ))

    # ExternalName Service in the jobs namespace, so job pods can reach MinIO by a stable name
    # regardless of which namespace it actually lives in — same shape the deleted
    # dev/setup-minio.sh applied.
    await apply_service(JOBS_NAMESPACE, client.V1Service(
        api_version="v1", kind="Service",
        metadata=client.V1ObjectMeta(name="minio-nagelfluh", namespace=JOBS_NAMESPACE),
        spec=client.V1ServiceSpec(
            type="ExternalName",
            external_name=f"minio.{MINIO_NAMESPACE}.svc.cluster.local",
            ports=[client.V1ServicePort(port=9000, target_port=9000, name="api")],
        ),
    ))

    await wait_deployment_available(MINIO_NAMESPACE, "minio")


class MinioProtocolHandler(StorageProtocolHandler):
    SECRET_CONFIG_KEYS = frozenset({"admin_access_key", "admin_secret_key"})

    def provision(self, project, backend) -> dict:
        return setup_project_storage(
            project.id, backend.config["endpoint"], backend.bucket_prefix,
            backend.config["admin_access_key"], backend.config["admin_secret_key"],
        )

    def mint(self, project, backend) -> dict:
        raise NotImplementedError(
            "MinIO short-lived credential minting (expiring service account / native STS) "
            "is not implemented yet"
        )

    async def test_connection(self, backend) -> None:
        client_ = get_minio_client_for_backend(
            backend.config["endpoint"], backend.config["admin_access_key"], backend.config["admin_secret_key"]
        )
        await asyncio.to_thread(lambda: list(client_.list_buckets()))

    def storage_base_url(self, project, backend) -> str:
        # fsspec scheme is s3:// (MinIO speaks the S3 API); backend.protocol is the 'minio'
        # identifier, not the URL scheme. One bucket per project — <bucket_prefix><project_id>.
        return f"s3://{backend.bucket_prefix}{project.id}"

    def fsspec_kwargs(self, backend, credentials, for_pod: bool = False) -> dict:
        public_endpoint = backend.config.get("public_endpoint")
        if public_endpoint:
            endpoint = public_endpoint
        elif for_pod:
            endpoint = _pod_endpoint(backend.config["endpoint"])
        else:
            endpoint = backend.config["endpoint"]
        client_kwargs = {"endpoint_url": endpoint}
        if settings.storage_tls_skip_verify:
            client_kwargs["verify"] = False
        return {
            "key": credentials.get("access_key"),
            "secret": credentials.get("secret_key"),
            "client_kwargs": client_kwargs,
        }

    def admin_credentials(self, backend) -> dict:
        return {
            "access_key": backend.config["admin_access_key"],
            "secret_key": backend.config["admin_secret_key"],
        }

    def bootstrap(self, config: dict) -> dict:
        """Real provisioning: bring up the host's Minikube if needed, mint/reuse a self-signed
        TLS cert, and apply the MinIO Deployment/Service/PV/PVC — then return this backend's
        admin credentials (the MinIO server's root account), in the same shape
        provision()/admin_credentials() already expect from `backend.config`.

        `console_url` is extra, UI-facing info no interface method asks for — `bootstrap()`
        returns a plain dict, so there's nothing stopping a handler from including whatever else
        is useful alongside the fields other methods rely on. The caller (prod/runall-production.sh)
        prints this config generically rather than special-casing "minio" to construct the URL
        itself; a protocol with no such concept (e.g. GCS) just omits the key."""
        # require_insecure_registries=False: MinIO is an object-storage server, not a container
        # registry — it has no use for Minikube's Docker daemon trusting insecure-registry CIDRs.
        # That requirement is docker-v2's own registry-protocol bootstrap()'s concern (which
        # already requests it itself when docker-v2 is the active registry protocol); requiring it
        # here too would force-restart this VM on every deploy whenever a different registry
        # protocol (e.g. gar) was active, exactly like the same bug fixed in
        # MinikubeClusterProvider.bootstrap() (cluster_provider.py).
        ensure_minikube_running(config, require_insecure_registries=False)
        # Pre-pull into minikube's Docker daemon before applying the Deployment, so its pod starts
        # instantly instead of racing a pull against a startup timeout — moved from the deleted
        # dev/prepull-images.sh/dev/images.env (see docs/plans/generic-deployment-orchestration.md,
        # Phase 3): this protocol owns MINIO_IMAGE, so it's the one place that needs to know it.
        subprocess.run(["minikube", "ssh", "--", "docker", "pull", MINIO_IMAGE], check=True)
        root_user = os.environ.get("MINIO_ROOT_USER", config.get("admin_access_key") or settings.minio_root_user)
        root_password = os.environ.get(
            "MINIO_ROOT_PASSWORD", config.get("admin_secret_key") or settings.minio_root_password)
        run_k8s(lambda: _bootstrap_async(root_user, root_password))
        console_url = f"https://{host_public_ip()}:{exposed_host_port(CONSOLE_NODE_PORT)}"
        return {
            **config, "admin_access_key": root_user, "admin_secret_key": root_password,
            "console_url": console_url,
        }

    def teardown(self, config: dict) -> None:
        """Delete the `minio` namespace bootstrap() created — cascading to the MinIO Deployment/
        Service/Secret/PVC inside it — plus the cluster-scoped `nagelfluh-minio` PersistentVolume,
        which isn't namespaced and so wouldn't go with the namespace (see
        docs/plans/generic-deployment-orchestration.md, Phase 7). The ExternalName Service this
        bootstrap() placed in the jobs namespace is left to the ClusterProvider's own teardown()
        (which removes that whole namespace); the persisted self-signed cert under
        NAGELFLUH_DATA_DIR is intentionally kept, exactly as it survives a `minikube delete`. NOTE:
        deleting the PV drops its host_path data — a full teardown of the object store, matching
        the intent of cleanup-all.sh; a re-bootstrap starts with empty buckets. Connects to the
        local Minikube via run_k8s (same as bootstrap()); if Minikube isn't running there's nothing
        to tear down."""
        async def _teardown_async() -> None:
            await delete_namespace(MINIO_NAMESPACE)
            await delete_persistent_volume("nagelfluh-minio")
        run_k8s(_teardown_async)
