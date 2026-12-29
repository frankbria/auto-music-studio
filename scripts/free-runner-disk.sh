#!/usr/bin/env bash
# Make room on a GitHub-hosted Ubuntu runner for the worker image (about 20 GB with the model weights built in).
#
# Runner disks differ by image: on 29 Dec 2026 ubuntu-latest had one 145 GB disk with 86 GB free (/mnt on the same
# disk), and the build peaked at 92 GB used; older images had about 14 GB free on / and a separate larger /mnt. So this
# removes the preinstalled SDKs the build never uses (about 32 GB) and moves Docker's storage (images, layers and
# BuildKit's cache) onto /mnt, which helps where /mnt is a separate disk and changes nothing where it isn't. It prints
# the free space before and after, and fails if Docker doesn't come back on /mnt.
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
