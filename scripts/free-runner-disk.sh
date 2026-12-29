#!/usr/bin/env bash
# Make room on a GitHub-hosted Ubuntu runner for the worker image (about 20 GB with the model weights built in).
#
# The root disk has roughly 14 GB free, less than the image. The runner also has a larger second disk at /mnt, so this
# removes the preinstalled SDKs the build never uses and moves Docker's storage (images, layers and BuildKit's cache)
# onto /mnt. It prints the free space before and after, and fails if Docker doesn't come back on the new disk.
set -euo pipefail

echo "Before:"
df -h / /mnt

sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc /usr/local/.ghcup /opt/hostedtoolcache/CodeQL \
  /usr/share/swift /usr/local/share/powershell /usr/local/share/chromium
docker image prune --all --force >/dev/null

sudo systemctl stop docker docker.socket
sudo mkdir -p /mnt/docker
config=/etc/docker/daemon.json
if [ -s "$config" ]; then
  sudo jq '. + {"data-root": "/mnt/docker"}' "$config" | sudo tee "$config.new" >/dev/null
else
  echo '{"data-root": "/mnt/docker"}' | sudo tee "$config.new" >/dev/null
fi
sudo mv "$config.new" "$config"
sudo systemctl start docker

root=$(docker info --format '{{.DockerRootDir}}')
if [ "$root" != "/mnt/docker" ]; then
  echo "::error::Docker's storage is at $root, not /mnt/docker"
  exit 1
fi

echo "After (Docker now stores images on /mnt):"
df -h / /mnt
