"""MinikubeClusterProvider — the 'minikube' Cluster.cluster_type.

Two on-ramps into the same `Cluster` row shape, exactly paralleling how `gke` has two on-ramps
(copy-paste script vs. `bootstrap()`) — see Design decision 3 in
docs/plans/minikube-provisioning-plugin.md:

  - **External/self-service** (unchanged, still core's job): an admin's own, separately-running
    minikube instance, registered via `MinikubeClusterForm.jsx` (this plugin's frontend bundle) +
    `POST /admin/clusters/register-callback` (core's `backend/routers/admin.py`, which only ever
    references the `cluster_type` value as a string — it needs no code change for this move).
  - **Local/default** (new): `bootstrap()`, invoked by `nagelfluh-bootstrap-provision` when
    `CLUSTER_TYPE=minikube` — starts/resizes the host's own Minikube (via `minikube_vm.py`,
    idempotent) and returns a `provider_config` holding a real kubeconfig, mirroring
    `GkeClusterProvider.bootstrap()` returning `{"endpoint", "ca_cert", "sa_key"}`.

Runtime connection mechanics stay identical to the generic 'kubeconfig' type — both are ultimately
just a stored kubeconfig dict/string (see `KubeconfigClusterProvider`, imported from core, not
duplicated — same relationship `GkeK8sClient` has to core's `K8sClient`)."""
import os

import yaml

from backend.services.cluster_providers.kubeconfig import KubeconfigClusterProvider
from backend.services.cluster_providers.nodeport_app_deployment import NodePortAppDeploymentMixin

from minikube_plugin.minikube_vm import ensure_minikube_running
from minikube_plugin.k8s_apply import ensure_namespace, run_k8s

_DEFAULT_JOBS_NAMESPACE = "nagelfluh-jobs"


def _local_kubeconfig() -> dict:
    path = os.path.expanduser(os.environ.get("KUBECONFIG", "~/.kube/config"))
    with open(path) as f:
        parsed = yaml.safe_load(f)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{path} did not parse as a kubeconfig mapping")
    return parsed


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
        that consumes this bootstrap()'s output), and return a real kubeconfig read back from the
        local `~/.kube/config` minikube itself just wrote — mirroring GkeClusterProvider.bootstrap
        returning a live credential instead of a passthrough."""
        ensure_minikube_running(provider_config)
        run_k8s(lambda: ensure_namespace(_DEFAULT_JOBS_NAMESPACE))
        return {"kubeconfig": _local_kubeconfig()}
