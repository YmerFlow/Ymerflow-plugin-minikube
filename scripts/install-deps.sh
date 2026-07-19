#!/bin/bash
# Install the host dependencies specific to the ymerflow-minikube plugin on Debian/Ubuntu.
#
# The main repo's scripts/install-deps-on-debian.sh installs only the generic deps every
# Nagelfluh deployment needs (python, node, kubectl, ...). This plugin's default stack — a local
# Minikube-on-Docker cluster with an in-cluster MinIO object store and self-hosted docker-v2
# registry — additionally needs:
#   - docker.io            (container runtime; Minikube's docker driver + the plugin's own
#                           `docker run` bootstrap containers + `docker build` for image builds)
#   - minikube             (the local Kubernetes cluster this plugin provisions)
#   - minio-client (mc)    (used by minikube_plugin/minio_service.py to provision buckets/users)
#
# Run this AFTER the main repo's scripts/install-deps-on-debian.sh, and only if you're using this
# plugin (i.e. BACKEND_PLUGINS includes plugins/ymerflow-minikube). A cloud deployment using a
# different cluster/registry/storage plugin does not need any of this.

set -e

. /etc/os-release
echo "Detected OS: $NAME $VERSION_ID"

ARCH=$(dpkg --print-architecture)
echo "Architecture: $ARCH"

# ==========================================
# 1. Docker
# ==========================================
echo ""
echo "=== Installing docker.io ==="
sudo apt-get update
sudo apt-get install -y docker.io docker-compose

# Add current user to docker group so minikube/docker work without sudo
if ! groups "$USER" | grep -q docker; then
    echo ""
    echo "Adding $USER to docker group..."
    sudo usermod -aG docker "$USER"
    echo "NOTE: You need to log out and back in (or run 'newgrp docker') for group membership to take effect."
fi

# Start and enable docker daemon
sudo systemctl enable --now docker

# ==========================================
# 2. minikube
# ==========================================
echo ""
echo "=== Installing minikube ==="
curl -sLO "https://storage.googleapis.com/minikube/releases/latest/minikube-linux-${ARCH}"
sudo install -o root -g root -m 0755 "minikube-linux-${ARCH}" /usr/local/bin/minikube
rm "minikube-linux-${ARCH}"
echo "minikube $(minikube version --short) installed"

# ==========================================
# 3. minio-client (MinIO Client)
# ==========================================
echo ""
echo "=== Installing minio-client (MinIO Client) ==="
MC_ARCH="$ARCH"
curl -sLO "https://dl.min.io/client/mc/release/linux-${MC_ARCH}/mc"
sudo install -o root -g root -m 0755 mc /usr/local/bin/minio-client
rm mc
echo "minio-client $(minio-client --version) installed"

# ==========================================
# Done
# ==========================================
echo ""
echo "============================================="
echo "ymerflow-minikube plugin dependencies installed!"
echo "============================================="
echo ""
echo "If you were just added to the 'docker' group, log out and back in"
echo "(or run: newgrp docker) before running ./dev/runall.sh."
echo ""
