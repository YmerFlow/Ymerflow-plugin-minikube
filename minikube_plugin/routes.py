"""HTTP route(s) this plugin adds to the host backend, via the `register_routers` ymerflow.hook.

The host calls `hooks.run.register_routers(app)` at startup (see the host's `backend/main.py`); this
module's `register_routers(app)` mounts the plugin's own FastAPI router onto it, exactly the way the
plugin already contributes cluster/storage/registry handlers and a frontend bundle through their
respective hooks. No "core is special" path — a plugin's routes ride the same channel core's do.

The single route here, `GET /static/assets/setup-minikube-remote.sh`, is the remote self-service
minikube-cluster registration script. It used to live in the host's `backend/routers/admin.py`
(and its template + provisioning helper in the host's `dev/`), but it is wholly minikube-specific —
it installs the `minikube` binary, `minikube start`s a VM, and extracts a kubeconfig via
`docker port minikube` — so it belongs here with the rest of this plugin's minikube support (see
docs/plans/done/generic-deployment-orchestration.md). The GENERIC half of the flow — the callback
`POST /admin/clusters/register-callback` that receives the resulting kubeconfig — stays in the host
backend, since it dispatches through `get_cluster_provider(cluster_type)` and is not minikube-
specific.

The endpoint is publicly reachable and unauthenticated by design: it's fetched by a bare `curl`
from whatever host the admin is registering, which has no YmerFlow session/cookie at all. The
single-use registration token (carried by the caller, not baked into this script) is what's
actually secret — see docs/plans/done/remote-cluster-provisioning-and-registry.md Design decision 5.
"""
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from backend.config import settings

from minikube_plugin.registry_protocol import DockerV2ProtocolHandler

_HERE = os.path.dirname(os.path.abspath(__file__))

router = APIRouter(tags=["Minikube"])


@router.get("/static/assets/setup-minikube-remote.sh", response_class=PlainTextResponse)
async def get_setup_minikube_remote_script():
    registry_host = settings.registry_public_host
    if not registry_host:
        raise HTTPException(status_code=500, detail="REGISTRY_PUBLIC_HOST is not configured")

    registry_user, registry_password = "ymerflow", "ymerflow"
    if settings.registry_auth:
        import base64
        decoded = base64.b64decode(settings.registry_auth).decode()
        registry_user, _, registry_password = decoded.partition(":")

    # The registry's self-signed cert IS its own CA (Level A TLS) — reuse this plugin's own
    # docker-v2 handler to fetch whatever cert it presents live, rather than duplicating the
    # ssl.get_server_certificate() call the host used to carry.
    try:
        ca_pem = DockerV2ProtocolHandler().fetch_ca_pem(
            {"host": registry_host, "port": settings.registry_public_port})
    except OSError as e:
        raise HTTPException(
            status_code=502,
            detail=f"Could not reach registry at {registry_host}:{settings.registry_public_port} to fetch its CA cert: {e}",
        )

    with open(os.path.join(_HERE, "setup-minikube-remote.sh.in")) as f:
        template = f.read()
    with open(os.path.join(_HERE, "provision-ymerflow-jobs.sh")) as f:
        provision_lib = f.read()

    script = (
        template
        # cluster_type travels as a query param so the host's cluster_register_callback creates the
        # pending row as "minikube" without hardcoding that literal itself (Design decision 5).
        .replace(
            "__CALLBACK_URL__",
            f"{settings.backend_base_url}/admin/clusters/register-callback?cluster_type=minikube",
        )
        .replace("__REGISTRY_PUBLIC_HOST__", registry_host)
        .replace("__REGISTRY_USER__", registry_user)
        .replace("__REGISTRY_PASSWORD__", registry_password)
        .replace("__REGISTRY_CA_PEM__", ca_pem.strip())
        .replace("__PROVISION_LIB__", provision_lib)
    )
    return PlainTextResponse(content=script, media_type="text/x-shellscript")


def register_routers(app):
    """ymerflow.hooks `register_routers` implementation — mount this plugin's router. Called by the
    host's `backend/main.py` via `hooks.run.register_routers(app)`. No prefix, so the route's full
    path is exactly what it was when the host served it (`/static/assets/setup-minikube-remote.sh`),
    keeping the client-side curl command in MinikubeClusterForm.jsx unchanged."""
    app.include_router(router)
