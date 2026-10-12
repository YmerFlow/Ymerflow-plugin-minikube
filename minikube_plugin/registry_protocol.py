"""docker-v2 protocol handler — wraps the self-hosted Docker Registry v2 that this plugin's
`bootstrap()` deploys inside Minikube (namespace `registry`, NodePort 30500, self-signed TLS,
htpasswd basic auth) — this was `dev/setup-registry.sh`, now ported into `kubernetes_asyncio`
calls (matching `app_deployment.py`'s style) and deleted, per
docs/plans/minikube-provisioning-plugin.md. This is the only registry protocol this plugin ships;
any other protocol (e.g. Google Artifact Registry) is a different plugin's job.

`RegistryBackend.config` shape for this protocol:
    {
        "user": "...",       # htpasswd basic-auth username
        "password": "...",   # htpasswd basic-auth password
        "host": "...",       # bare host/IP, no scheme or port (config.env REGISTRY_PUBLIC_HOST)
        "port": 30500,       # NodePort the registry is published on
    }

Every method here is genuinely per-backend-parametrized: it reads `config` (this specific
backend's connection info) rather than global `settings` — same pattern
`storage_protocol.py` follows. `image_url`/`pull_credentials`/`configure_push_auth`/
`test_connection` all take `config` explicitly (no held instance state), consistent with every
other ABC method here and with how `StorageProtocolHandler`/`ClusterProvider` handlers are
called — `get_registry_protocol_handler()` hands back a fresh, stateless instance each time.

Self-signed TLS (Level A: encrypt, skip server-identity verification — see
docs/plans/done/self-signed-tls-minio-registry.md) is a `docker-v2`-specific concern: the CA-
fetch logic lives here (`fetch_ca_pem`), adapted from `backend/routers/admin.py`'s
`_fetch_registry_ca_pem`. Nothing in the ABC has any concept of CA pinning — a protocol that
doesn't need it (a real managed registry with a CA-issued cert) simply never implements anything
resembling this."""
import base64
import ipaddress
import json
import os
import ssl
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
import asyncio

import bcrypt
from kubernetes_asyncio import client

from backend.config import settings
from backend.services.registry_protocols import RegistryProtocolHandler
from minikube_plugin.minikube_vm import ensure_minikube_running, data_dir
from minikube_plugin.k8s_apply import (
    ensure_namespace, apply_secret, apply_config_map, apply_deployment, apply_service,
    wait_deployment_available, run_k8s, delete_namespace,
)

DEFAULT_PORT = 30500
REGISTRY_NAMESPACE = "registry"
JOBS_NAMESPACE = "ymerflow-jobs"

# Pinned exactly like dev/images.env (kept in manual sync with it).
REGISTRY_IMAGE = "registry:2.8.3"

# google/go-containerregistry's crane, used by push_image() below — daemonless/rootless and takes
# a per-invocation --insecure flag to accept this registry's self-signed cert, whereas trusting it
# in the host dockerd's own TLS config is system-wide and disruptive (see push_image()'s docstring).
CRANE_IMAGE = "gcr.io/go-containerregistry/crane:debug"


def _host_port(config: dict) -> tuple:
    host = config.get("host")
    if not host:
        raise ValueError("docker-v2 registry config is missing 'host'")
    port = config.get("port") or settings.registry_public_port
    return host, port


def _direct_host_port(config: dict) -> tuple:
    """The DIRECT (bootstrap-only) node-IP:NodePort address the registry is actually served on —
    used for every host-side push and for the bootstrap-only image pulls. See
    docs/plans/registry-public-vs-direct-address.md."""
    host = config.get("direct_host")
    if not host:
        raise ValueError("docker-v2 registry config is missing 'direct_host'")
    port = config.get("direct_port") or settings.registry_direct_port
    return host, port


def _minikube_ip() -> str:
    try:
        proc = subprocess.run(["minikube", "ip"], capture_output=True, text=True, check=True)
        return proc.stdout.strip() or "127.0.0.1"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "127.0.0.1"


def _ensure_self_signed_cert(cert_dir: str, host: str) -> tuple[str, str]:
    """Reuses a persisted cert if one already exists under YMERFLOW_DATA_DIR (survives
    `minikube delete`), otherwise mints a new one — same openssl invocation as the deleted
    dev/setup-registry.sh, plus `host` (REGISTRY_PUBLIC_HOST/config['host']) in the SAN list.
    Level A TLS means clients skip server-identity verification when *connecting through code
    that opts into it* (test_connection/fetch_ca_pem above, in-cluster job pulls) — but the host's
    own `docker login`/`docker push` (prod/runall-minikube.sh Step 5) go through the system's
    regular Docker client, which does NOT skip hostname verification, so `host` must actually be
    present or those fail with an x509 'certificate is valid for ... not ...' error."""
    cert_file = os.path.join(cert_dir, "tls.crt")
    key_file = os.path.join(cert_dir, "tls.key")
    if os.path.exists(cert_file) and os.path.exists(key_file):
        return cert_file, key_file

    os.makedirs(cert_dir, exist_ok=True)
    minikube_ip = _minikube_ip()
    try:
        ipaddress.ip_address(host)
        host_san = f"IP:{host}"
    except ValueError:
        host_san = f"DNS:{host}"
    subprocess.run([
        "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
        "-keyout", key_file, "-out", cert_file,
        "-days", "3650", "-subj", "/CN=registry",
        "-addext",
        f"subjectAltName=DNS:registry,DNS:registry.registry.svc.cluster.local,"
        f"DNS:localhost,IP:127.0.0.1,IP:{minikube_ip},{host_san}",
    ], check=True, capture_output=True)
    os.chmod(key_file, 0o600)
    return cert_file, key_file


def _bcrypt_htpasswd(user: str, password: str) -> str:
    """Docker Registry v2's htpasswd auth requires bcrypt (the -apr1/MD5 htpasswd form used by
    nginx elsewhere in this repo is rejected)."""
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    return f"{user}:{hashed}"


_REGISTRY_CONFIG_YML = """\
version: 0.1
log:
  fields:
    service: registry
storage:
  filesystem:
    rootdirectory: /var/lib/registry
  delete:
    enabled: true
auth:
  htpasswd:
    realm: ymerflow-registry
    path: /auth/htpasswd
http:
  addr: :5000
  tls:
    certificate: /certs/tls.crt
    key: /certs/tls.key
  headers:
    X-Content-Type-Options: [nosniff]
"""


async def _bootstrap_async(api_client, user: str, password: str, direct_host: str) -> None:
    cert_dir = os.path.join(data_dir(), "certs", "registry")
    # The self-signed cert only needs to cover the DIRECT address it is actually served on at
    # :30500 — the PUBLIC name (e.g. registry.<domain>) is served by the nginx edge's own cert.
    cert_file, key_file = _ensure_self_signed_cert(cert_dir, direct_host)
    with open(cert_file, "rb") as f:
        cert_bytes = f.read()
    with open(key_file, "rb") as f:
        key_bytes = f.read()

    await ensure_namespace(api_client, REGISTRY_NAMESPACE)
    await ensure_namespace(api_client, JOBS_NAMESPACE)

    await apply_secret(
        api_client, REGISTRY_NAMESPACE, "registry-tls", secret_type="kubernetes.io/tls",
        data={
            "tls.crt": base64.b64encode(cert_bytes).decode(),
            "tls.key": base64.b64encode(key_bytes).decode(),
        },
    )
    await apply_secret(
        api_client, REGISTRY_NAMESPACE, "registry-htpasswd",
        string_data={"htpasswd": _bcrypt_htpasswd(user, password)},
    )
    await apply_config_map(api_client, REGISTRY_NAMESPACE, "registry-config", {"config.yml": _REGISTRY_CONFIG_YML})

    deployment = client.V1Deployment(
        api_version="apps/v1", kind="Deployment",
        metadata=client.V1ObjectMeta(name="registry", namespace=REGISTRY_NAMESPACE),
        spec=client.V1DeploymentSpec(
            replicas=1,
            selector=client.V1LabelSelector(match_labels={"app": "registry"}),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels={"app": "registry"}),
                spec=client.V1PodSpec(containers=[client.V1Container(
                    name="registry",
                    image=REGISTRY_IMAGE,
                    image_pull_policy="IfNotPresent",
                    ports=[client.V1ContainerPort(container_port=5000, name="http")],
                    env=[client.V1EnvVar(name="REGISTRY_HTTP_SECRET", value="ymerflow-registry-secret")],
                    volume_mounts=[
                        client.V1VolumeMount(name="config", mount_path="/etc/docker/registry", read_only=True),
                        client.V1VolumeMount(name="registry-storage", mount_path="/var/lib/registry"),
                        client.V1VolumeMount(name="tls-certs", mount_path="/certs", read_only=True),
                        client.V1VolumeMount(name="htpasswd", mount_path="/auth", read_only=True),
                    ],
                )], volumes=[
                    client.V1Volume(name="config", config_map=client.V1ConfigMapVolumeSource(name="registry-config")),
                    client.V1Volume(name="registry-storage", empty_dir=client.V1EmptyDirVolumeSource()),
                    client.V1Volume(name="tls-certs", secret=client.V1SecretVolumeSource(secret_name="registry-tls")),
                    client.V1Volume(name="htpasswd", secret=client.V1SecretVolumeSource(
                        secret_name="registry-htpasswd",
                        items=[client.V1KeyToPath(key="htpasswd", path="htpasswd")],
                    )),
                ]),
            ),
        ),
    )
    await apply_deployment(api_client, REGISTRY_NAMESPACE, deployment)

    await apply_service(api_client, REGISTRY_NAMESPACE, client.V1Service(
        api_version="v1", kind="Service",
        metadata=client.V1ObjectMeta(name="registry", namespace=REGISTRY_NAMESPACE),
        spec=client.V1ServiceSpec(
            type="NodePort",
            selector={"app": "registry"},
            ports=[client.V1ServicePort(port=5000, target_port=5000, node_port=DEFAULT_PORT, name="http")],
        ),
    ))
    await apply_service(api_client, JOBS_NAMESPACE, client.V1Service(
        api_version="v1", kind="Service",
        metadata=client.V1ObjectMeta(name="registry", namespace=JOBS_NAMESPACE),
        spec=client.V1ServiceSpec(
            type="ExternalName",
            external_name=f"registry.{REGISTRY_NAMESPACE}.svc.cluster.local",
            ports=[client.V1ServicePort(port=5000, target_port=5000, name="http")],
        ),
    ))

    await wait_deployment_available(api_client, REGISTRY_NAMESPACE, "registry", timeout_seconds=60)


class DockerV2ProtocolHandler(RegistryProtocolHandler):
    def image_prefix(self, config: dict) -> str:
        host, port = _host_port(config)
        return f"{host}:{port}"

    def image_url(self, config: dict, repository: str, tag: str) -> str:
        return f"{self.image_prefix(config)}/{repository}:{tag}"

    def direct_image_prefix(self, config: dict) -> str:
        host, port = _direct_host_port(config)
        return f"{host}:{port}"

    def direct_image_url(self, config: dict, repository: str, tag: str) -> str:
        return f"{self.direct_image_prefix(config)}/{repository}:{tag}"

    async def pull_credentials(self, config: dict) -> dict:
        # Static htpasswd credential — never expires (expires_at=None means "reuse the
        # pod-launch-time value", see Design decision 4 in
        # docs/plans/registry-backend-hooks.md), no minting/refresh needed.
        return {
            "username": config.get("user"),
            "password": config.get("password"),
            "expires_at": None,
        }

    def configure_push_auth(self, config: dict) -> None:
        """`docker login host:port -u user --password-stdin` — preserves today's
        docker/build.sh behavior (see that file's `docker login "${REGISTRY_URL}" -u
        "${REGISTRY_USER}" --password-stdin` line)."""
        host, port = _direct_host_port(config)
        password = config.get("password", "")
        subprocess.run(
            ["docker", "login", f"{host}:{port}", "-u", config.get("user", ""), "--password-stdin"],
            input=password.encode(),
            check=True,
        )

    def push_image(self, local_image_ref: str, config: dict, repository: str, tag: str) -> str:
        """`docker save` the locally-built image to a tarball, then push it via a throwaway
        `crane` container with a per-invocation `--insecure` flag — moved verbatim from
        `prod/runall-minikube.sh`'s `push_image()` bash function (see
        docs/plans/generic-deployment-orchestration.md, Design decision 1). crane sidesteps
        trusting this registry's self-signed cert in the host dockerd's own (system-wide)
        TLS config, which would need `sudo` plus either an `insecure-registries` daemon restart
        (disruptive: restarts every container on the host, including Minikube's own, since it runs
        on the docker driver) or a manual CA drop into
        `/etc/docker/certs.d/<host:port>/ca.crt`. Auth is a throwaway `~/.docker/config.json`-shaped
        file (basic-auth entry, matching `configure_push_auth()`'s own credential) mounted
        read-only into the container; the whole per-push workdir is a TemporaryDirectory, cleaned
        up unconditionally."""
        # Push to the DIRECT address (self-signed node-IP:NodePort), but RETURN the PUBLIC ref:
        # the pushed content is the SAME manifest/blobs in the SAME registry pod regardless of which
        # ingress reached it, and the public ref is the canonical one persisted downstream (e.g.
        # Environment.docker_image). See docs/plans/registry-public-vs-direct-address.md.
        host, port = _direct_host_port(config)
        remote_ref = self.direct_image_url(config, repository, tag)
        return_ref = self.image_url(config, repository, tag)
        user = config.get("user", "")
        password = config.get("password", "")

        with tempfile.TemporaryDirectory() as workdir:
            auth_b64 = base64.b64encode(f"{user}:{password}".encode()).decode()
            with open(os.path.join(workdir, "config.json"), "w") as f:
                json.dump({"auths": {f"{host}:{port}": {"auth": auth_b64}}}, f)

            tar_path = os.path.join(workdir, "image.tar")
            # stdout redirected to stderr: crane push prints the digest-qualified ref it
            # pushed to stdout, which would otherwise leak onto the same stdout stream
            # yf-build-and-push uses to print the resolved (tag-based) image ref,
            # corrupting it into a two-line "digest-ref\ntag-ref" string that then gets
            # persisted verbatim as Environment.docker_image and rejected by Kubernetes
            # as an invalid image reference.
            subprocess.run(["docker", "save", local_image_ref, "-o", tar_path], stdout=sys.stderr, check=True)
            subprocess.run([
                "docker", "run", "--rm", "--network", "host",
                "-v", f"{workdir}:/work:ro",
                "-e", "DOCKER_CONFIG=/work",
                "--entrypoint", "crane", CRANE_IMAGE,
                "push", "--insecure", "/work/image.tar", remote_ref,
            ], stdout=sys.stderr, check=True)

        return return_ref

    async def test_connection(self, config: dict) -> None:
        """Validate connectivity/credentials by hitting the registry's v2 API root with basic
        auth. The registry's cert is self-signed (Level A TLS — encrypt, skip server-identity
        verification), so certificate verification is intentionally disabled here, same as
        fetch_ca_pem's raw TLS handshake below."""
        host, port = _host_port(config)
        url = f"https://{host}:{port}/v2/"
        request = urllib.request.Request(url)
        user = config.get("user", "")
        password = config.get("password", "")
        if user or password:
            auth = base64.b64encode(f"{user}:{password}".encode()).decode()
            request.add_header("Authorization", f"Basic {auth}")

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        def _do_request():
            try:
                with urllib.request.urlopen(request, timeout=10, context=ctx) as resp:
                    resp.read()
            except urllib.error.HTTPError as e:
                # A registry that reaches the v2 API and rejects credentials is reachable but
                # misconfigured/misauthenticated — surface that distinctly from a network failure.
                raise RuntimeError(f"docker-v2 registry at {host}:{port} rejected the request: HTTP {e.code}") from e
            except urllib.error.URLError as e:
                raise RuntimeError(f"Could not reach docker-v2 registry at {host}:{port}: {e.reason}") from e

        await asyncio.to_thread(_do_request)

    async def is_reachable(self, config: dict) -> bool:
        """Whether the PUBLIC registry address answers its v2 API right now (any HTTP response —
        including a 401 — counts as reachable; only a network/TLS failure counts as not-yet). Used
        by app_deployment to gate applying the backend Deployment until the public pull address
        (the nginx TLS edge) is live on a first boot. TLS verification is skipped so it works for
        the self-signed direct address AND a real edge cert alike, and it keys on nothing
        certbot-specific — external TLS termination passes immediately. See
        docs/plans/registry-public-vs-direct-address.md."""
        host, port = _host_port(config)
        url = f"https://{host}:{port}/v2/"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        def _probe() -> bool:
            try:
                with urllib.request.urlopen(url, timeout=5, context=ctx) as resp:
                    resp.read(0)
                return True
            except urllib.error.HTTPError:
                return True
            except (urllib.error.URLError, OSError):
                return False

        return await asyncio.to_thread(_probe)

    def bootstrap(self, config: dict) -> dict:
        """Real provisioning: bring up the host's Minikube if needed, mint/reuse a self-signed
        TLS cert + bcrypt htpasswd credential, and apply the registry Deployment/Service — then
        return the enriched config `pull_credentials`/`image_url`/etc. already expect."""
        ensure_minikube_running(config)
        # Pre-pull into minikube's Docker daemon before applying the Deployment, so its pod starts
        # instantly instead of racing a pull against a startup timeout — moved from the deleted
        # dev/prepull-images.sh/dev/images.env (see docs/plans/generic-deployment-orchestration.md,
        # Phase 3): this protocol owns REGISTRY_IMAGE, so it's the one place that needs to know it.
        subprocess.run(["minikube", "ssh", "--", "docker", "pull", REGISTRY_IMAGE], check=True)
        user = os.environ.get("REGISTRY_USER", config.get("user") or "ymerflow")
        password = os.environ.get("REGISTRY_PASSWORD", config.get("password") or "ymerflow")
        # Direct (bootstrap-only) address: the self-signed node-IP:NodePort the registry actually
        # runs on — used for every host-side PUSH and for the bootstrap-only image pulls
        # (frontend/nginx, the yf-deploy-app deployer Job, the migration/db-update Jobs) that happen
        # BEFORE the public nginx TLS edge exists. The runall scripts default REGISTRY_DIRECT_HOST
        # to the host's primary LAN IP (the value REGISTRY_PUBLIC_HOST historically used). See
        # docs/plans/registry-public-vs-direct-address.md.
        direct_host = (config.get("direct_host") or settings.registry_direct_host
                       or settings.registry_public_host)
        if not direct_host:
            raise ValueError(
                "docker-v2 bootstrap needs a direct node-IP:NodePort address to push/pull the "
                "bootstrap-only images on — set REGISTRY_DIRECT_HOST in config.env (or "
                "'direct_host' in REGISTRY_CONFIG_JSON). The runall scripts default it to the "
                "host's primary LAN IP."
            )
        direct_port = config.get("direct_port") or settings.registry_direct_port
        # Public (internet-facing) address for post-edge pulls (backend Deployment + runner /
        # Environment.docker_image). Defaults to the DIRECT address when no public host is
        # configured — then public == direct and the whole split is inert, byte-for-byte today's
        # single-address behaviour (robustness requirement 1).
        host = config.get("host") or settings.registry_public_host or direct_host
        port = config.get("port") or settings.registry_public_port
        run_k8s(lambda api_client: _bootstrap_async(api_client, user, password, direct_host))
        return {**config, "user": user, "password": password,
                "host": host, "port": port,
                "direct_host": direct_host, "direct_port": direct_port}

    def teardown(self, config: dict) -> None:
        """Delete the `registry` namespace bootstrap() created — which cascades to the registry
        Deployment/Service/Secrets/ConfigMap inside it (see
        docs/plans/generic-deployment-orchestration.md, Phase 7). The ExternalName Service this
        bootstrap() also placed in the jobs namespace is left to the ClusterProvider's own
        teardown() (which removes that whole namespace); the persisted self-signed cert under
        YMERFLOW_DATA_DIR is intentionally kept, exactly as it survives a `minikube delete`, so a
        later re-bootstrap reuses it. Connects to the local Minikube via run_k8s (same as
        bootstrap()); if Minikube isn't running there's nothing to tear down."""
        run_k8s(lambda api_client: delete_namespace(api_client, REGISTRY_NAMESPACE))

    def fetch_ca_pem(self, config: dict) -> str:
        """The registry's self-signed cert IS its own CA (Level A TLS — see
        docs/plans/done/self-signed-tls-minio-registry.md), so we can just fetch whatever cert
        it presents live over TLS rather than needing filesystem/Secret access to wherever this
        plugin's bootstrap() happened to persist it."""
        host, port = _host_port(config)
        return ssl.get_server_certificate((host, port))
