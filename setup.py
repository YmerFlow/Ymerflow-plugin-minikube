"""ymerflow-minikube — 'minikube' cluster type + 'minio' storage type + 'docker-v2' registry type
backend plugin for Ymerflow (nagelfluh.hooks entry points). See
docs/plans/minikube-provisioning-plugin.md."""
import json
import os
import subprocess
import tempfile

from setuptools import setup, find_packages
from setuptools.command.build_py import build_py

HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND_SRC = os.path.join(HERE, "frontend")
FRONTEND_DIST = os.path.join(HERE, "minikube_plugin", "frontend_dist")


def _build_frontend():
    try:
        from ymerflow_plugin_build import build_frontend
    except ImportError as e:
        raise RuntimeError(
            "ymerflow_plugin_build is required to build this plugin's frontend. Install it first:\n"
            "  pip install 'git+https://github.com/SagebrushGeoTools/Ymerflow-plugin-sdk.git'\n"
            "(or set NAGELFLUH_SKIP_FRONTEND_BUILD=1 for a metadata-only install)."
        ) from e

    with open(os.path.join(FRONTEND_SRC, "package.json")) as f:
        pkg = json.load(f)
    npm_name = pkg["name"]
    npm_version = pkg["version"]

    src_dir = tempfile.mkdtemp(prefix="nf-backend-plugin-src-")
    subprocess.run(
        ["npm", "pack", "--pack-destination", src_dir, FRONTEND_SRC],
        check=True,
    )
    build_frontend(npm_name, npm_version, FRONTEND_DIST, npm_source_dir=src_dir)


class BuildWithFrontend(build_py):
    def run(self):
        if os.environ.get("NAGELFLUH_SKIP_FRONTEND_BUILD") != "1":
            _build_frontend()
        super().run()


setup(
    name='ymerflow-plugin-minikube',
    version='0.1.0',
    description="Minikube cluster type + MinIO storage type + docker-v2 registry type backend plugin for Ymerflow (nagelfluh.hooks entry points).",
    packages=find_packages(include=['minikube_plugin', 'minikube_plugin.*']),
    python_requires=">=3.9",
    install_requires=[
        # minio_service.py / storage_protocol.py's admin client.
        'minio',
        # cluster_provider.py's local kubeconfig parsing.
        'PyYAML',
        # storage_protocol.py / registry_protocol.py's Deployment/Service/Secret/PV/PVC apply.
        'kubernetes-asyncio',
        # registry_protocol.py's bcrypt htpasswd generation for the registry's basic auth.
        'bcrypt<5.0.0',
        # NOTE: ymerflow-plugin-build is a BUILD dependency, not a runtime one — it is declared in
        # pyproject.toml's [build-system].requires so build-isolated installs can import it. The
        # running server never imports it (the frontend is built once, at install time).
    ],
    cmdclass={'build_py': BuildWithFrontend},
    package_data={'minikube_plugin': [
        'frontend_dist/**/*', 'frontend_dist/*',
        # Shell files served/spliced by routes.py's setup-minikube-remote.sh endpoint (moved here
        # from the host's dev/ — they are wholly minikube-specific).
        'setup-minikube-remote.sh.in', 'provision-nagelfluh-jobs.sh',
    ]},
    include_package_data=True,
    entry_points={
        'nagelfluh.hooks': [
            'frontend_bundles          = minikube_plugin:frontend_bundles',
            'cluster_provider_handlers = minikube_plugin:cluster_provider_handlers',
            'storage_protocol_handlers = minikube_plugin:storage_protocol_handlers',
            'registry_protocol_handlers = minikube_plugin:registry_protocol_handlers',
            'register_routers          = minikube_plugin:register_routers',
        ],
    },
)
