import React, { useEffect, useRef, useState } from 'react';
import { apiFetch, apiBase } from './api';
import { generateUUID } from './uuid';

const POLL_INTERVAL_MS = 3000;

// See docs/plans/minikube-cluster-registration-ux.md and
// docs/plans/minikube-provisioning-plugin.md. Unlike KubeconfigClusterForm, this type never asks
// the admin to paste a kubeconfig back — `value`/`onChange` (provider_config) go completely
// unused here; the backend fills provider_config in later via the registration callback. On a
// fresh (non-edit) selection, a registration token is generated client-side the moment this
// component mounts and the setup command is shown immediately, with no backend round trip.
// `onDiscovered` (ClusterFormModal-only prop, other provider forms ignore it) is called once
// polling finds the Cluster row the callback created for that token.
//
// This plugin frontend is a separate module-federation bundle: the host shares only react /
// react-dom / react-query, NOT react-bootstrap — so this uses plain elements with the host's
// global Bootstrap CSS classes rather than importing react-bootstrap (which wouldn't resolve at
// build time), and polls `apiFetch` directly rather than using the host's
// useAdminClusterByRegistrationToken react-query hook (also a host internal it can't import) —
// mirrors plugins/ymerflow-gcp/frontend/src/GkeClusterForm.jsx exactly.
export default function MinikubeClusterForm({ isEdit, existingCluster, onDiscovered }) {
  const [copied, setCopied] = useState(false);
  const [token] = useState(() => generateUUID());
  const [discovered, setDiscovered] = useState(false);
  const pollRef = useRef(null);
  const onDiscoveredRef = useRef(onDiscovered);
  onDiscoveredRef.current = onDiscovered;

  useEffect(() => {
    if (isEdit) return undefined;
    pollRef.current = setInterval(async () => {
      try {
        const res = await apiFetch(`/admin/clusters/by-registration-token?token=${encodeURIComponent(token)}`);
        if (!res.ok) return; // 404 until the callback lands — next tick retries
        const data = await res.json();
        clearInterval(pollRef.current);
        setDiscovered(true);
        onDiscoveredRef.current?.(data);
      } catch {
        // transient — next tick retries
      }
    }, POLL_INTERVAL_MS);
    return () => clearInterval(pollRef.current);
  }, [isEdit, token]);

  if (isEdit) {
    const status = existingCluster?.provisioning_status;
    if (status === 'pending') {
      return (
        <p className="text-muted">
          The setup script's configuration was received, but this cluster hasn't been activated
          yet. Check "Active" below and click Save to activate it.
        </p>
      );
    }
    if (status === 'failed') {
      return (
        <p className="text-danger">
          The connection test after the setup script's callback failed. Re-run the setup command
          on the target host (safe to re-paste) to retry, then edit this cluster again.
        </p>
      );
    }
    return (
      <p className="text-muted">
        Connected — no further action needed. This cluster's kubeconfig was captured by its
        one-time setup script and isn't editable here.
      </p>
    );
  }

  const command = `curl -fsSL ${apiBase()}/static/assets/setup-minikube-remote.sh | REGISTER_TOKEN=${token} bash`;

  const handleCopy = () => {
    navigator.clipboard.writeText(command).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    });
  };

  return (
    <div>
      <div className="alert alert-info py-2">
        Run this command in an SSH shell on the target host (Docker + sudo already installed
        there) to provision and register this cluster. It installs minikube if needed, trusts the
        registry, provisions Kueue/RBAC, and registers the cluster back here automatically.
      </div>
      <div className="d-flex align-items-center gap-2 mb-2">
        <code
          className="flex-grow-1 px-2 py-1 rounded"
          style={{ background: '#f6f8fa', fontSize: 13, wordBreak: 'break-all' }}
        >
          {command}
        </code>
        <button
          type="button"
          className="btn btn-sm btn-outline-secondary"
          onClick={handleCopy}
          title={copied ? 'Copied!' : 'Copy'}
          aria-label={copied ? 'Copied!' : 'Copy'}
        >
          <i className={`fa ${copied ? 'fa-check' : 'fa-copy'}`}></i>
        </button>
      </div>
      {discovered ? (
        <p className="text-success small mb-0">
          ✓ Configuration received. Fill in the fields below and click Save to activate.
        </p>
      ) : (
        <p className="text-muted small mb-0 d-flex align-items-center gap-2">
          <span className="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span>
          Waiting for the setup command to be run...
        </p>
      )}
    </div>
  );
}
