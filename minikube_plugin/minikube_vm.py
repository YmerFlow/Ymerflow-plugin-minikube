"""Shared Minikube VM lifecycle helper, ported from the deleted `dev/setup-minikube.sh`.

This is shared, idempotent infrastructure any of the three bootstrap() hooks in this plugin
(`MinikubeClusterProvider`, `MinioProtocolHandler`, `DockerV2ProtocolHandler`) can call to make
sure the host's local Minikube VM is up before doing their own K8s-API work — `bootstrap()` for
the storage/registry axes needs a reachable K8s API just as much as the cluster axis does, and
`nagelfluh-bootstrap-provision` (backend/bin/nagelfluh-bootstrap-provision) does not guarantee
which axis's bootstrap() runs first. Making `ensure_minikube_running()` idempotent and callable
from all three means correctness doesn't depend on that ordering: whichever axis's bootstrap()
happens to run first brings the VM up for the other two, and every later call is a fast no-op
(same "check-before-act" idempotency every bootstrap() in this codebase already relies on).

Runs from inside the `nagelfluh-backend:prod` bootstrap container (`docker run`, see
prod/runall-minikube.sh / dev/runall.sh Step 4d/5b), which is started with the host's Docker
socket, `~/.minikube`, `~/.kube`, and `NAGELFLUH_DATA_DIR` bind-mounted, and `--network host` (so
`minikube start`'s docker driver controls the host's real Docker daemon, its state persists on the
host across bootstrap runs, and the resulting kubeconfig's `127.0.0.1:<port>` server address is
actually reachable from inside the container) — see Design decision 2 in
docs/plans/minikube-provisioning-plugin.md.
"""
import json
import logging
import os
import subprocess

logger = logging.getLogger(__name__)

DEFAULT_CPUS = 4
DEFAULT_MEMORY = 16384
DEFAULT_DISK_SIZE = 30000
DEFAULT_EXPOSE_PORTS = "30080 30500 9000:30900 9001:30901"
DEFAULT_LISTEN_ADDRESS = "0.0.0.0"
DEFAULT_DATA_DIR = os.path.expanduser("~/.nagelfluh/data")

_PROFILE_CONFIG_PATH = os.path.expanduser("~/.minikube/profiles/minikube/config.json")


def data_dir() -> str:
    """NAGELFLUH_DATA_DIR as seen INSIDE the bootstrap container — bind-mounted at the same path
    it has on the host (Design decision 2), so this is also the right base for the storage/
    registry axes' own persisted TLS certs."""
    return os.environ.get("NAGELFLUH_DATA_DIR", DEFAULT_DATA_DIR)


def host_public_ip() -> str:
    """LAN IP other machines use to reach this host — same detection
    prod/runall-production.sh uses for SERVER_URL/MINIKUBE_APISERVER_IPS (`hostname -I | awk
    '{print $1}'`). socket.gethostbyname(socket.gethostname()) is unreliable here (commonly
    resolves to 127.0.1.1 on Debian/Ubuntu via /etc/hosts). Used by the storage/registry axes'
    bootstrap() to build human-facing URLs (e.g. MinioProtocolHandler's console_url) without each
    reimplementing host-IP detection."""
    return subprocess.run(
        ["hostname", "-I"], check=True, capture_output=True, text=True,
    ).stdout.split()[0]


def exposed_host_port(node_port: int, expose_ports: str | None = None) -> int:
    """Host port MINIKUBE_EXPOSE_PORTS maps the given NodePort to — the same `host[:node]` spec
    parsing ensure_minikube_running() uses to build --ports= flags (bare specs map identity).
    Lets a bootstrap() build a correct human-facing URL even if the operator remapped the
    default host ports."""
    expose_ports = expose_ports or os.environ.get("MINIKUBE_EXPOSE_PORTS", DEFAULT_EXPOSE_PORTS)
    for spec in expose_ports.split():
        host, _, node = spec.partition(":")
        if int(node or host) == node_port:
            return int(host)
    return node_port


def _run(args, **kwargs):
    logger.info("+ %s", " ".join(args))
    return subprocess.run(args, check=True, **kwargs)


def _chown_to_host_owner() -> None:
    """Defensive fix-up for the case where bootstrap runs as root inside a container that
    bind-mounts the host's ~/.minikube / ~/.kube: anything `minikube start` writes there would land
    root-owned on the HOST, breaking the invoking user's own `minikube`/`kubectl` afterward. If
    HOST_UID/HOST_GID are set (by whatever launched such a container, from `id -u`/`id -g`), chown
    the two directories back to that user.

    A no-op when unset — which is now the normal case: both dev/runall.sh and
    prod/runall-production.sh run bootstrap natively as the host user (env/bin/python, not a
    root container), so nothing here ever fires. Kept only so a hypothetical containerized,
    root-mounted invocation still cleans up after itself."""
    host_uid = os.environ.get("HOST_UID")
    host_gid = os.environ.get("HOST_GID")
    if not host_uid or not host_gid:
        return
    for path in (os.path.expanduser("~/.minikube"), os.path.expanduser("~/.kube")):
        if os.path.exists(path):
            _run(["chown", "-R", f"{host_uid}:{host_gid}", path])


def _minikube_status_running() -> bool:
    try:
        proc = subprocess.run(
            ["minikube", "status", "--format={{.Host}}"], capture_output=True, text=True)
    except FileNotFoundError:
        return False
    return proc.stdout.strip() == "Running"


def _has_insecure_registries() -> bool:
    proc = subprocess.run(
        ["minikube", "ssh", "--", "cat", "/etc/docker/daemon.json"],
        capture_output=True, text=True)
    return "insecure-registries" in (proc.stdout or "")


def _host_port_published(host_port: str) -> bool:
    proc = subprocess.run(["docker", "port", "minikube"], capture_output=True, text=True)
    for line in (proc.stdout or "").splitlines():
        if f"0.0.0.0:{host_port}" in line or line.strip().endswith(f":{host_port}"):
            return True
    return False


def _profile_config_value(key: str, default: int = 0) -> int:
    if not os.path.exists(_PROFILE_CONFIG_PATH):
        return default
    try:
        with open(_PROFILE_CONFIG_PATH) as f:
            return int(json.load(f).get(key, default))
    except (OSError, ValueError, json.JSONDecodeError):
        return default


def ensure_minikube_running(config: dict | None = None, require_insecure_registries: bool = True) -> None:
    """Idempotently ensure the host's local Minikube VM is running, with the required ports
    published and NAGELFLUH_DATA_DIR bind-mounted. A no-op once the VM is already up in the
    desired shape.

    Env-var driven (MINIKUBE_CPUS/MINIKUBE_MEMORY/... — same names config.env.example already
    documents), mirroring the deleted dev/setup-minikube.sh exactly rather than inventing a new
    JSON config shape for what was always a flat set of env-var knobs; `config` (this cluster's
    provider_config / CLUSTER_CONFIG_JSON) is honored as a fallback default for each knob so an
    explicit override still works if ever set that way.

    require_insecure_registries: whether the caller actually needs Minikube's Docker daemon
    configured to trust the insecure-registry CIDRs a self-hosted registry (docker-v2) needs —
    that need is docker-v2-specific, not a property of running on Minikube at all (a managed,
    real-TLS-cert registry like GAR needs none of this). Callers that DO need it (docker-v2's own
    registry-protocol bootstrap()) default to True, unchanged. MinikubeClusterProvider.bootstrap()
    (the cluster axis) passes False: it has no opinion on the registry axis's protocol, and
    forcing a `minikube stop`/restart here on every deploy just because insecure-registries
    happens not to be configured — even when the active registry (e.g. gar) never needed it —
    was pure unnecessary churn (this has happened — a minikube+gar mixed deployment was restarted
    on every single `nagelfluh-bootstrap-provision` run for no reason).

    Design decision 4 (docs/plans/minikube-provisioning-plugin.md): growing the disk size requires
    `minikube delete` (destroys all VM-local state — Postgres/MinIO/registry data survives via the
    NAGELFLUH_DATA_DIR host bind-mount, but every image must be rebuilt/re-pulled). Rather than an
    interactive CONFIRM prompt (no TTY inside the bootstrap container), this refuses and raises
    unless MINIKUBE_ALLOW_RECREATE=1 is set.
    """
    config = config or {}
    cpus = int(os.environ.get("MINIKUBE_CPUS", config.get("cpus", DEFAULT_CPUS)))
    memory = int(os.environ.get("MINIKUBE_MEMORY", config.get("memory", DEFAULT_MEMORY)))
    disk_size = int(os.environ.get("MINIKUBE_DISK_SIZE", config.get("disk_size", DEFAULT_DISK_SIZE)))
    expose_ports = os.environ.get("MINIKUBE_EXPOSE_PORTS", config.get("expose_ports", DEFAULT_EXPOSE_PORTS))
    listen_address = os.environ.get("MINIKUBE_LISTEN_ADDRESS", config.get("listen_address", DEFAULT_LISTEN_ADDRESS))
    apiserver_ips = os.environ.get("MINIKUBE_APISERVER_IPS", config.get("apiserver_ips", ""))
    allow_recreate = os.environ.get("MINIKUBE_ALLOW_RECREATE", "") == "1"

    start_flags = [f"--listen-address={listen_address}"]
    for spec in expose_ports.split():
        start_flags.append(f"--ports={spec}" if ":" in spec else f"--ports={spec}:{spec}")
    for ip in apiserver_ips.split():
        start_flags.append(f"--apiserver-ips={ip}")

    needs_restart = False

    if _minikube_status_running():
        logger.info("Minikube is running, checking configuration...")
        if require_insecure_registries and not _has_insecure_registries():
            logger.info("Minikube is not configured for insecure registries — stopping to reconfigure")
            _run(["minikube", "stop"])
            needs_restart = True
        else:
            for spec in expose_ports.split():
                host_port = spec.split(":")[0]
                if not _host_port_published(host_port):
                    logger.info(
                        "Host port %s not published — recreating minikube "
                        "(data preserved via the NAGELFLUH_DATA_DIR bind mount)", host_port)
                    _run(["minikube", "delete"])
                    needs_restart = True
                    break
    else:
        logger.info("Minikube is not running")
        needs_restart = True

    if os.path.exists(_PROFILE_CONFIG_PATH) and _minikube_status_running():
        current_disk = _profile_config_value("DiskSize")
        current_memory = _profile_config_value("Memory")
        if current_disk < disk_size:
            if not allow_recreate:
                raise RuntimeError(
                    f"Existing minikube disk size ({current_disk}MB) is smaller than required "
                    f"({disk_size}MB). Growing it requires `minikube delete` + recreate — "
                    f"Postgres/MinIO/registry data survives via the NAGELFLUH_DATA_DIR host bind-"
                    f"mount, but every image must be rebuilt/re-pulled. Re-run bootstrap with "
                    f"MINIKUBE_ALLOW_RECREATE=1 to allow this."
                )
            logger.warning(
                "MINIKUBE_ALLOW_RECREATE=1 set — deleting and recreating minikube "
                "(disk size %sMB -> %sMB)", current_disk, disk_size)
            _run(["minikube", "delete"])
            needs_restart = True
        elif current_memory < memory:
            logger.info(
                "Stopping and restarting minikube with more memory (%sMB -> %sMB)",
                current_memory, memory)
            _run(["minikube", "stop"])
            needs_restart = True

    if needs_restart:
        target_data_dir = data_dir()
        os.makedirs(target_data_dir, exist_ok=True)
        logger.info("Starting minikube (host data directory: %s)", target_data_dir)
        _run([
            "minikube", "start",
            f"--cpus={cpus}", f"--memory={memory}", f"--disk-size={disk_size}",
            "--mount", f"--mount-string={target_data_dir}:/mnt/nagelfluh-data",
            "--insecure-registry=10.0.0.0/8",
            "--insecure-registry=192.168.0.0/16",
            "--insecure-registry=172.16.0.0/12",
            # This bootstrap container always runs as root (needs root to reach the host's Docker
            # socket, see the module docstring) — minikube's docker driver otherwise refuses to
            # start under root out of caution about permissions on ~/.minikube, which here is a
            # deliberate bind-mount, not an accident.
            "--force",
            *start_flags,
        ])

    if _minikube_status_running():
        _run(["minikube", "ssh", "--", "sudo", "mkdir", "-p",
              "/mnt/nagelfluh-data/postgres", "/mnt/nagelfluh-data/minio"])

    _chown_to_host_owner()
