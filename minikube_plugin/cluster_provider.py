"""MinikubeClusterProvider — the 'minikube' Cluster.cluster_type.

Two on-ramps into the same `Cluster` row shape, exactly paralleling how `gke` has two on-ramps
(copy-paste script vs. `bootstrap()`) — see Design decision 3 in
docs/plans/minikube-provisioning-plugin.md:

  - **External/self-service** (unchanged, still core's job): an admin's own, separately-running
    minikube instance, registered via `MinikubeClusterForm.jsx` (this plugin's frontend bundle) +
    `POST /admin/clusters/register-callback` (core's `backend/routers/admin.py`, which only ever
    references the `cluster_type` value as a string — it needs no code change for this move).
  - **Local/default** (new): `bootstrap()`, invoked by `yf-bootstrap-provision` when
    `CLUSTER_TYPE=minikube` — starts/resizes the host's own Minikube (via `minikube_vm.py`,
    idempotent) and returns a `provider_config` holding a real kubeconfig, mirroring
    `GkeClusterProvider.bootstrap()` returning `{"endpoint", "ca_cert", "sa_key"}`.

Runtime connection mechanics stay identical to the generic 'kubeconfig' type — both are ultimately
just a stored kubeconfig dict/string (see `KubeconfigClusterProvider`, imported from core, not
duplicated — same relationship `GkeK8sClient` has to core's `K8sClient`)."""
import asyncio
import base64
import os

import yaml

from backend.services.cluster_providers.kubeconfig import KubeconfigClusterProvider
from backend.services.cluster_providers.nodeport_app_deployment import NodePortAppDeploymentMixin
from backend.services.cluster_job_provisioning import teardown_cluster_job_ready

from minikube_plugin.minikube_vm import ensure_minikube_running
from minikube_plugin.k8s_apply import (
    ensure_namespace, apply_persistent_volume, delete_persistent_volume, run_k8s,
)

_DEFAULT_JOBS_NAMESPACE = "ymerflow-jobs"

_POSTGRES_PV_NAME = "ymerflow-postgres"
_POSTGRES_PV_YAML = os.path.join(os.path.dirname(__file__), "postgres-pv.yaml")


def _load_postgres_pv() -> dict:
    with open(_POSTGRES_PV_YAML) as f:
        return yaml.safe_load(f)

# path-based kubeconfig field -> its inline-data equivalent, per the kubeconfig v1 schema.
_CERT_PATH_KEYS = {
    "certificate-authority": "certificate-authority-data",
    "client-certificate": "client-certificate-data",
    "client-key": "client-key-data",
}


def _flatten_kubeconfig(parsed: dict) -> dict:
    """Embed any file-path-referenced certs (certificate-authority/client-certificate/client-key)
    as inline base64 data instead, mirroring `kubectl config view --flatten`. Minikube's own
    kubeconfig references these by path on the HOST filesystem (e.g. ~/.minikube/ca.crt) — fine
    for this bootstrap container, which has that same path bind-mounted, but this dict is also
    stored as CLUSTER_CONFIG_JSON and read by the in-cluster yf-deploy-app Job, which has
    no access to the host filesystem at all. Must run here, before the paths go out of scope."""
    for section_key, entry_key in (("clusters", "cluster"), ("users", "user")):
        for entry in parsed.get(section_key) or []:
            inner = entry.get(entry_key) or {}
            for path_key, data_key in _CERT_PATH_KEYS.items():
                path = inner.pop(path_key, None)
                if path:
                    with open(os.path.expanduser(path), "rb") as f:
                        inner[data_key] = base64.b64encode(f.read()).decode()
    return parsed


def _local_kubeconfig() -> dict:
    path = os.path.expanduser(os.environ.get("KUBECONFIG", "~/.kube/config"))
    with open(path) as f:
        parsed = yaml.safe_load(f)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{path} did not parse as a kubeconfig mapping")
    return _flatten_kubeconfig(parsed)


class MinikubeClusterProvider(NodePortAppDeploymentMixin, KubeconfigClusterProvider):
    """Runtime connection mechanics are identical to the generic 'kubeconfig' type — both are
    ultimately just a stored kubeconfig dict/string. The only real difference is the registration
    UX: no Cluster row exists at all until the admin actually runs the self-service setup command
    on the target host and its callback lands at POST /admin/clusters/register-callback — see
    docs/plans/minikube-cluster-registration-ux.md. self_service_registration=True is what drives
    that: the setup command (built entirely client-side, in MinikubeClusterForm.jsx — no backend
    round trip) is what admin_create_cluster refuses to accept a direct POST for. That flag has no
    bearing on the config.env-driven default row this plugin's own bootstrap() below provisions —
    it's created directly by the seed migration, never through the self-service flow.

    App hosting is NodePort-based, identical to same-as-backend (NodePortAppDeploymentMixin) —
    both ultimately expose the frontend on a host-published NodePort, which is exactly how a
    minikube deployment reaches the app today."""

    self_service_registration = True

    def bootstrap(self, provider_config: dict) -> dict:
        """Start/resize the host's own Minikube (idempotent — see minikube_vm.py), make sure the
        job-execution namespace exists (Kueue/RBAC readiness itself is out of scope here — that's
        core's provider-agnostic `ensure_cluster_job_ready()`, called once by the seed migration
        that consumes this bootstrap()'s output), apply the static hostPath Postgres
        PersistentVolume (moved here from the host repo's k8s/storage/persistent-volumes.yaml —
        see docs/plans/done/postgres-pv-per-cluster-provider.md), and return a real kubeconfig read back
        from the local `~/.kube/config` minikube itself just wrote — mirroring
        GkeClusterProvider.bootstrap returning a live credential instead of a passthrough."""
        # require_insecure_registries=False: the cluster axis has no opinion on which registry
        # protocol is active — that requirement belongs to docker-v2's OWN registry-protocol
        # bootstrap() (registry_protocol.py), which already requests it itself when docker-v2 is
        # the active protocol. Requiring it here too meant every deploy force-restarted this VM
        # whenever a different registry protocol (e.g. gar) was active, since it never configures
        # insecure-registries and never will.
        ensure_minikube_running(provider_config, require_insecure_registries=False)
        run_k8s(lambda api_client: ensure_namespace(api_client, _DEFAULT_JOBS_NAMESPACE))
        run_k8s(lambda api_client: apply_persistent_volume(api_client, _load_postgres_pv()))
        return {"kubeconfig": _local_kubeconfig()}

    def teardown(self, provider_config: dict) -> None:
        """Delete the jobs namespace + Kueue clusterqueue/resourceflavor via the shared,
        provider-agnostic `teardown_cluster_job_ready()` (moved here from the deleted
        `dev/cleanup-minikube.sh`), plus the cluster-scoped Postgres PersistentVolume
        `bootstrap()` applies (not namespaced, so it doesn't go with the jobs namespace deletion —
        same treatment storage_protocol.py's MinioProtocolHandler.teardown() gives the MinIO PV).
        Per Design decision 6 this deliberately does NOT run `minikube stop`/`minikube delete` — VM
        destruction stays a manual, explicit operation; only the k8s-level resources this
        provider's `bootstrap()` applied are removed.

        Connects via the local kubeconfig minikube already wrote (same path `bootstrap()` reads
        back), not `provider_config` — a teardown run may follow a `minikube delete`/recreate where
        the stored provider_config's embedded kubeconfig is stale, whereas the live `~/.kube/config`
        always points at the current VM. If Minikube isn't running at all, connecting will fail —
        acceptable: there's nothing to tear down in that case, and the operator would have deleted
        the VM already."""
        k8s_client = self.connect({"kubeconfig": _local_kubeconfig()}, _DEFAULT_JOBS_NAMESPACE)
        asyncio.run(teardown_cluster_job_ready(k8s_client, _DEFAULT_JOBS_NAMESPACE))
        run_k8s(lambda api_client: delete_persistent_volume(api_client, _POSTGRES_PV_NAME))
