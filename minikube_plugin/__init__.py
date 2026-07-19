"""ymerflow-minikube — a backend plugin for the Ymerflow host.

It registers a `minikube` `Cluster.cluster_type`, a `minio` `StorageBackend.protocol`, and a
`docker-v2` `RegistryBackend.protocol` through the `nagelfluh.hooks` `cluster_provider_handlers` /
`storage_protocol_handlers` / `registry_protocol_handlers` entry points that the host backend
discovers at runtime via ``importlib.metadata.entry_points(group='nagelfluh.hooks')`` (see
``backend/hooks.py``) — exactly the same mechanism `plugins/ymerflow-gcp` uses for `gke`/`gcs`/
`gar`.

This plugin moved the local self-hosted infrastructure stack — Minikube itself, the in-cluster
MinIO server, and the in-cluster docker-v2 registry — out of core, per
docs/plans/minikube-provisioning-plugin.md: real provisioning that used to live in
`dev/setup-minikube.sh`/`dev/setup-minio.sh`/`dev/setup-registry.sh` (now deleted) is implemented
here as each protocol/provider's `bootstrap()` hook, invoked by the host's
`nagelfluh-bootstrap-provision` entry point exactly like `ymerflow-gcp`'s `gke`/`gcs`/`gar`
`bootstrap()`s are. No new database models/migrations are needed — every method here operates on
the host's existing `Cluster`/`StorageBackend`/`RegistryBackend` rows.

The one route this plugin adds — `GET /static/assets/setup-minikube-remote.sh`, the remote
self-service minikube-cluster setup script — is registered through the `register_routers`
nagelfluh.hook (see `routes.py`); it moved out of the host's `backend/routers/admin.py` because it
is wholly minikube-specific (see docs/plans/done/generic-deployment-orchestration.md). The generic
half of that flow, the callback `POST /admin/clusters/register-callback`, stays in the host backend
(it dispatches through `get_cluster_provider(cluster_type)` and is not minikube-specific).
"""


def frontend_bundles():
    """Declare frontend bundles shipped as package data — the MinikubeClusterForm/MinioStorageForm
    admin-UI forms this plugin now owns."""
    import os
    dist = os.path.join(os.path.dirname(__file__), 'frontend_dist')
    if not os.path.isdir(dist):
        return []
    return [{
        'name': 'minikube_plugin',
        'display_name': 'Ymerflow Minikube Plugin',
        'dist_dir': dist,
        'entry': 'remoteEntry.js',
    }]


def cluster_provider_handlers():
    """Register the 'minikube' Cluster.cluster_type."""
    from minikube_plugin.cluster_provider import MinikubeClusterProvider
    return [("minikube", MinikubeClusterProvider)]


def storage_protocol_handlers():
    """Register the 'minio' StorageBackend.protocol."""
    from minikube_plugin.storage_protocol import MinioProtocolHandler
    return [("minio", MinioProtocolHandler)]


def registry_protocol_handlers():
    """Register the 'docker-v2' RegistryBackend.protocol."""
    from minikube_plugin.registry_protocol import DockerV2ProtocolHandler
    return [("docker-v2", DockerV2ProtocolHandler)]


def register_routers(app):
    """Mount this plugin's FastAPI router(s) — the remote minikube setup-script endpoint. Called
    by the host's backend/main.py via hooks.run.register_routers(app)."""
    from minikube_plugin.routes import register_routers as _register
    _register(app)
