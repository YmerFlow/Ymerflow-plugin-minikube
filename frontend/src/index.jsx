import React from 'react'
import MinikubeClusterForm from './MinikubeClusterForm'
import MinioStorageForm from './MinioStorageForm'

// Registration lives in an exported init() the host calls on every plugin load (after
// resetHooks()), so the hooks survive in-tab auth transitions rather than vanishing after the
// first import. See docs/plans/done/plugin-init-function-registration.md.
export function init() {
  if (typeof window === 'undefined' || !window.__ymerflow_registerHook) {
    console.error('[ymerflow-minikube-plugin] window.__ymerflow_registerHook not available')
    return
  }

  // selfServiceRegistration: true tells ClustersAdminPanel.jsx this type's Cluster row is created
  // by its own out-of-band flow (an external setup script's callback), not the generic
  // POST /admin/clusters — mirrors the backend ClusterProvider.self_service_registration flag.
  // See docs/plans/minikube-cluster-registration-ux.md and
  // docs/plans/minikube-provisioning-plugin.md.
  window.__ymerflow_registerHook('cluster_provider_forms', () => [
    { type: 'minikube', title: 'Minikube (self-service)', Component: MinikubeClusterForm, selfServiceRegistration: true },
  ])

  window.__ymerflow_registerHook('storage_protocol_forms', () => [
    { type: 'minio', title: 'MinIO', Component: MinioStorageForm },
  ])
}
