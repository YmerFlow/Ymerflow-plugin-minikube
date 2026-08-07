# Publicly-reachable MinIO pod endpoint — Plan

## Goal

Replace `MinioProtocolHandler._pod_endpoint()`'s hardcoded dev-only string rewrite with an
optional, explicitly-configured **public endpoint** for MinIO. When set, that single address is
always used — for pods and for the backend process alike — regardless of which registered
`Cluster` a job pod actually runs on. Needed for the minikube+GKE hybrid direction: today the
function implicitly assumes the job pod always runs in the same cluster MinIO itself lives in,
which stops being true once a second, remote cluster (e.g. `gke`) is registered and a job is
dispatched to it.

**Explicitly not doing:** per-cluster addressing. There is no map of `cluster → endpoint` and no
"is this pod's cluster the same one MinIO lives on" comparison. The chosen topology is one
physical MinIO instance with, optionally, one publicly-reachable address that every cluster —
including the local one, if configured — reaches it through the same way. If a public endpoint is
configured, it wins outright; there is exactly one pod-facing address in that case, used
unconditionally, not a fallback for "the other" cluster.

## Background — current state

(Confirmed by reading the code.)

- `minikube_plugin/storage_protocol.py:51-68`, `_pod_endpoint(endpoint: str)`:
  ```python
  def _pod_endpoint(endpoint: str) -> str:
      if not endpoint:
          return endpoint
      return endpoint.replace(
          "https://localhost:9000",
          "https://minio-nagelfluh.nagelfluh-jobs.svc.cluster.local:9000",
      ).replace(
          "http://localhost:9000",
          "http://minio-nagelfluh.nagelfluh-jobs.svc.cluster.local:9000",
      )
  ```
  Its own docstring is explicit about the assumption: *"In prod the ConfigMap already sets the
  in-cluster service name as the endpoint, so this is a no-op there."* — i.e. in prod
  `backend.endpoint` is already the in-cluster DNS name and this function does nothing; in dev
  `backend.endpoint` is `https://localhost:9000` (reached via port-forward from the developer's
  machine) and this function rewrites it to the in-cluster name for the pod. Either way, there is
  exactly **one** pod-facing address per `StorageBackend` row today, chosen by a literal string
  match — and that address is only reachable from within the cluster MinIO itself runs on.
- Called from `fsspec_kwargs(self, backend, credentials, for_pod: bool = False)` (same file,
  line 224-225): `endpoint = _pod_endpoint(backend.endpoint) if for_pod else backend.endpoint`.
  This signature does **not** need to change — no new parameter, no core-repo ABC change, no
  `Cluster` resolution at any call site. Everything needed to make this decision (whether a public
  endpoint is configured) already lives on the `StorageBackend` row itself. What does change is
  *where* the decision is made: once `public_endpoint` can also apply to `for_pod=False`, the
  `if/else` in `fsspec_kwargs()` itself — not just inside `_pod_endpoint()` — needs to check it
  first.
- The admin-facing form for this backend, `frontend/src/MinioStorageForm.jsx`, already edits
  `backend.config` via explicit named fields (`admin_access_key`, `admin_secret_key`) bound through
  a plain `value`/`onChange` pair — there's no free-form JSON editor to fall back on, so the new
  config key needs a matching field added here.
- Net effect today: with exactly one cluster ever running jobs, and that cluster always being the
  one MinIO itself is deployed on, the string-match model is sufficient. It silently breaks for a
  pod on a *different* cluster: the literal match won't fire, so `backend.endpoint` (the in-cluster
  DNS name, resolvable only inside minikube) is handed to the pod unchanged and is simply
  unreachable.

## Design decisions

1. **Config key name and semantics.** Add one new optional field to `backend.config`:
   `public_endpoint`. When set (non-empty), it is used unconditionally — no cluster comparison, no
   per-cluster map, no distinction between pod and backend callers. When unset, fall back to
   exactly today's behavior: `for_pod=True` gets the two literal `localhost:9000` rewrites,
   `for_pod=False` gets `backend.endpoint` as-is. So single-cluster/dev setups that never configure
   it see zero change.

2. **Backend-side use (`for_pod=False`).** `public_endpoint`, once set, is reachable from anywhere
   — including the backend process itself — so it is used for both `for_pod=True` and
   `for_pod=False` callers alike when configured. There's no separate opt-in flag: presence of
   `public_endpoint` is the opt-in for both paths. This also covers the case of the backend itself
   later moving off the MinIO cluster (e.g. a remote/managed deployment), since it no longer
   depends on `backend.endpoint` being reachable from wherever the backend process runs.

## Phases

### Phase 1 — `MinioProtocolHandler` only (this plugin; no host-repo changes)

- In `fsspec_kwargs()`, resolve the endpoint as: if `backend.config.get("public_endpoint")` is set
  (non-empty), use it — for both `for_pod=True` and `for_pod=False`. Otherwise fall through to
  today's behavior unchanged: `for_pod=True` → `_pod_endpoint(backend.endpoint)` (the existing two
  `.replace()` calls), `for_pod=False` → `backend.endpoint` as-is.
- `_pod_endpoint()` itself is untouched (still just the dev-only localhost rewrite) — the new
  `public_endpoint` check sits in `fsspec_kwargs()`, ahead of the existing `for_pod` branch, since
  it now short-circuits both arms rather than only the pod-facing one.
- `fsspec_kwargs()`'s own signature is unchanged — still just `for_pod: bool = False`.
- `MinioStorageForm.jsx`: add the one new field (`public_endpoint`) as a plain labeled input, same
  pattern as `admin_access_key`/`admin_secret_key`. Empty/absent means "not configured, use today's
  behavior."
- No change to `bootstrap()`'s MinIO Deployment/Service/PV.

### Phase 2 — Verify

- **Single-cluster regression** (today's prod/dev topology, `public_endpoint` unset): confirm a
  minikube-run job's `storage_kwargs` are byte-identical to before this change.
- **Public endpoint configured**: confirm `fsspec_kwargs()` carries the configured public address
  regardless of which cluster a job is dispatched to — including the local minikube cluster, since
  the point is "always use it once set," not "only when different from home cluster." Also confirm
  `for_pod=False` picks it up too (backend-side use). Can be exercised by setting the config field
  and inspecting `fsspec_kwargs()` output directly for both `for_pod` values, without needing a
  second real cluster.
- **Cross-cluster** (once a second cluster is registered — separate effort): confirm a job
  dispatched there resolves the configured public address and that a real fsspec read/write
  against MinIO succeeds from a pod running there.

## Implementation order

1. Phase 1 (this plugin only — no host-repo prerequisite).
2. Phase 2 verification — the cross-cluster half is gated on a second `Cluster` actually existing
   to test against.

## Open questions

- Whether the public address is stable enough to hardcode into `StorageBackend.config` as-is, or
  needs to be re-resolved periodically (e.g. if it's DNS-based rather than a fixed IP) — out of
  scope here, but affects whether the config value is "set once" or needs a refresh path later.
- Whether making MinIO publicly reachable at all (network/ingress/firewall side) is handled by a
  separate effort — this plan only covers the application-level address-selection logic once that
  reachability exists.
