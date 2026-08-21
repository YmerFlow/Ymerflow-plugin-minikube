"""ymerflow-minikube — 'minikube' cluster type + 'minio' storage type + 'docker-v2' registry type
backend plugin for Ymerflow (nagelfluh.hooks entry points). See
docs/plans/minikube-provisioning-plugin.md."""
import json
import os
import platform
import stat
import subprocess
import tempfile
import urllib.request

from setuptools import setup, find_packages
from setuptools.command.build_py import build_py
from setuptools.command.editable_wheel import editable_wheel

HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND_SRC = os.path.join(HERE, "frontend")
FRONTEND_DIST = os.path.join(HERE, "minikube_plugin", "frontend_dist")
MC_BIN_DIR = os.path.join(HERE, "minikube_plugin", "bin")

# minio-client (mc) is a standalone Go binary MinIO ships per-platform; there is no pip package for
# it, and its admin/IAM API (user/policy management, used by minio_service.py) is not covered by the
# `minio` Python SDK — hence the CLI. We download the matching build into this plugin's own package
# data at install time, so the binary travels WITH the plugin instead of having to be baked into the
# host's core backend image. minio_service.py calls it by that bundled path (with a PATH fallback).
_MC_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def _download_minio_client():
    system = platform.system().lower()          # 'linux' | 'darwin'
    arch = _MC_ARCH.get(platform.machine().lower())
    if system not in ("linux", "darwin") or arch is None:
        raise RuntimeError(
            f"no minio-client build for this platform ({platform.system()}/{platform.machine()}); "
            "set NAGELFLUH_SKIP_MC_DOWNLOAD=1 to skip and provide `minio-client` on PATH instead."
        )
    dest = os.path.join(MC_BIN_DIR, "minio-client")
    if os.path.exists(dest):
        return  # already downloaded (idempotent — a big binary, don't re-fetch every rebuild)
    url = f"https://dl.min.io/client/mc/release/{system}-{arch}/mc"
    os.makedirs(MC_BIN_DIR, exist_ok=True)
    print(f"Downloading minio-client from {url} ...")
    urllib.request.urlretrieve(url, dest)
    os.chmod(dest, os.stat(dest).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _build_frontend():
    try:
        from ymerflow_plugin_build import build_frontend
    except ImportError as e:
        raise RuntimeError(
            "ymerflow_plugin_build is required to build this plugin's frontend. Install it first:\n"
            "  pip install 'git+https://github.com/YmerFlow/Ymerflow-plugin-sdk.git@nagelfluh'\n"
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


def _prebuild():
    if os.environ.get("NAGELFLUH_SKIP_FRONTEND_BUILD") != "1":
        _build_frontend()
    if os.environ.get("NAGELFLUH_SKIP_MC_DOWNLOAD") != "1":
        _download_minio_client()


class BuildWithFrontend(build_py):
    def run(self):
        _prebuild()
        super().run()


class EditableWithFrontend(editable_wheel):
    def run(self):
        _prebuild()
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
    cmdclass={'build_py': BuildWithFrontend, 'editable_wheel': EditableWithFrontend},
    package_data={'minikube_plugin': [
        'frontend_dist/**/*', 'frontend_dist/*',
        # Shell files served/spliced by routes.py's setup-minikube-remote.sh endpoint (moved here
        # from the host's dev/ — they are wholly minikube-specific).
        'setup-minikube-remote.sh.in', 'provision-nagelfluh-jobs.sh',
        # minio-client binary downloaded by _download_minio_client() at build time.
        'bin/minio-client', 'bin/*',
        # Postgres hostPath PersistentVolume applied by MinikubeClusterProvider.bootstrap() — see
        # docs/plans/done/postgres-pv-per-cluster-provider.md.
        'postgres-pv.yaml',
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
