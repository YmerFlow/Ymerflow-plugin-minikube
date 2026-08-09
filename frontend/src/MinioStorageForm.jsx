import React from 'react';

// This plugin frontend is a separate module-federation bundle: the host shares only react /
// react-dom / react-query, NOT react-bootstrap — so this uses plain elements with the host's
// global Bootstrap CSS classes rather than importing react-bootstrap's Card/Form components
// (which wouldn't resolve at build time) — mirrors GkeClusterForm.jsx/GcsStorageForm.jsx.
export default function MinioStorageForm({ value, onChange }) {
  return (
    <>
      <div className="card mb-3 bg-light">
        <div className="card-body">
          <h6 className="card-title">How do I get this?</h6>
          <div className="text-muted small mb-0">
            MinIO's root user already has full admin access, but handing its password to
            Nagelfluh directly isn't great practice — create a dedicated admin user instead.
            Adjust the endpoint and root credentials below to match your own MinIO deployment
            (drop <code>--insecure</code> if it has a trusted certificate):
            <pre className="mb-1 mt-2">{`mc --insecure alias set myminio https://localhost:9000 minioadmin minioadmin
mc --insecure admin user add myminio myadminuser myadminpass123
mc --insecure admin policy attach myminio consoleAdmin --user myadminuser`}</pre>
            <code>myadminuser</code> / <code>myadminpass123</code> aren't printed by anything —
            you choose them yourself in the <code>admin user add</code> command above. Enter
            those same two values as the Admin Access Key / Admin Secret Key below.
          </div>
        </div>
      </div>
      <div className="mb-3">
        <label className="form-label">Endpoint</label>
        <input
          className="form-control"
          value={value.endpoint || ''}
          onChange={e => onChange({ ...value, endpoint: e.target.value })}
        />
      </div>
      <div className="mb-3">
        <label className="form-label">Admin Access Key</label>
        <input
          className="form-control"
          value={value.admin_access_key || ''}
          onChange={e => onChange({ ...value, admin_access_key: e.target.value })}
        />
      </div>
      <div className="mb-3">
        <label className="form-label">Admin Secret Key</label>
        <input
          type="password"
          className="form-control"
          value={value.admin_secret_key || ''}
          onChange={e => onChange({ ...value, admin_secret_key: e.target.value })}
        />
      </div>
      <div className="mb-3">
        <label className="form-label">Public Endpoint (optional)</label>
        <input
          className="form-control"
          value={value.public_endpoint || ''}
          onChange={e => onChange({ ...value, public_endpoint: e.target.value })}
        />
        <div className="form-text">
          Address MinIO is reachable at from anywhere — including job pods on any cluster and the
          backend process itself. Leave blank to use the default endpoint rewriting behavior for a
          single local cluster.
        </div>
      </div>
    </>
  );
}
