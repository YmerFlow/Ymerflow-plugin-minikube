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
`bootstrap()`s are. No new database models/migrations/routes are needed — every method here
operates on the host's existing `Cluster`/`StorageBackend`/`RegistryBackend` rows, and the
external/self-service minikube registration flow (`POST /admin/clusters/register-callback`, the
remote setup script) stays in core untouched (it only ever references `cluster_type="minikube"` as
a string).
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
