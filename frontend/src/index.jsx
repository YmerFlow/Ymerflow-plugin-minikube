import React from 'react'
import MinikubeClusterForm from './MinikubeClusterForm'
import MinioStorageForm from './MinioStorageForm'

if (typeof window !== 'undefined' && window.__nagelfluh_registerHook) {
  // selfServiceRegistration: true tells ClustersAdminPanel.jsx this type's Cluster row is created
  // by its own out-of-band flow (an external setup script's callback), not the generic
  // POST /admin/clusters — mirrors the backend ClusterProvider.self_service_registration flag.
  // See docs/plans/minikube-cluster-registration-ux.md and
  // docs/plans/minikube-provisioning-plugin.md.
  window.__nagelfluh_registerHook('cluster_provider_forms', () => [
    { type: 'minikube', title: 'Minikube (self-service)', Component: MinikubeClusterForm, selfServiceRegistration: true },
  ])

  window.__nagelfluh_registerHook('storage_protocol_forms', () => [
    { type: 'minio', title: 'MinIO', Component: MinioStorageForm },
  ])
} else {
  console.error('[ymerflow-minikube-plugin] window.__nagelfluh_registerHook not available')
}
